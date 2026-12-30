import ctypes as c
import io
import plistlib
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from hangar import __main__ as cli
from hangar import health, memory, monitor
from hangar.engine import GIB

START = 1_000_000


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.local, self.phone, self.warnings = [], [], []
        self.inspect = Mock(return_value=None)
        self.now, self.awake = START, 500
        self.alerts = self.new()

    def new(self, **options):
        settings = dict(
            ntfy=True, notify=self.local.append, publish=self.phone.append, inspect=self.inspect
        )
        return memory.Alerts(**(settings | options))

    def step(self, level, *, wall=60, awake=None):
        self.now += wall
        self.awake += wall if awake is None else awake
        self.alerts.observe(self.root, self.now, self.awake, level, self.warnings.append)

    def feed(self, level, count):
        """Return the minute offsets at which a local notice arrived."""
        seen = []
        for minute in range(count):
            before = len(self.local)
            self.step(level)
            seen += [minute] * (len(self.local) - before)
        return seen


class Qualification(Base):
    def test_warning_needs_five_continuous_minutes(self):
        self.assertEqual(self.feed("warning", 5), [])
        self.step("normal")
        self.assertEqual(self.feed("warning", 6), [5])
        self.assertIn("WARNING", self.local[0])

    def test_critical_needs_one_minute(self):
        self.assertEqual(self.feed("critical", 2), [1])
        self.assertIn("CRITICAL", self.local[0])

    def test_critical_time_counts_toward_warning(self):
        self.assertEqual(self.feed("warning", 4), [])
        self.step("critical")
        self.step("warning")
        self.assertEqual(len(self.local), 1)
        self.assertIn("WARNING", self.local[0])

    def test_discontinuities_restart_timers(self):
        for wall, awake, level in (
            (60, 60, None),
            (121, 121, "warning"),
            (90, 10, "warning"),
            (3600, 60, "warning"),
            (-600, 60, "warning"),
            (0, 0, "warning"),
        ):
            with self.subTest(wall=wall, awake=awake, level=level):
                self.alerts = self.new()
                self.feed("warning", 5)
                self.step(level, wall=wall, awake=awake)
                self.assertEqual(self.feed("warning", 4), [])
        self.assertEqual(self.local, [])

    def test_two_minute_gap_is_continuous(self):
        for _ in range(4):
            self.step("warning", wall=120)
        self.assertEqual(len(self.local), 1)

    def test_two_second_jitter_does_not_cost_a_sample(self):
        for level, wall, count, expected in (
            ("critical", 59.8, 2, 1),
            ("critical", 58, 2, 1),
            ("critical", 57.9, 2, 0),
            ("warning", 59.8, 6, 1),
            ("warning", 59.5, 6, 0),
        ):
            with self.subTest(level=level, wall=wall):
                self.setUp()
                for _ in range(count):
                    self.step(level, wall=wall)
                self.assertEqual(len(self.local), expected)

    def test_jitter_does_not_delay_rearming_or_recovery(self):
        for level, count, expected in (("critical", 2, 1), ("warning", 6, 1), ("critical", 2, 2)):
            for _ in range(count):
                self.step(level, wall=59.8)
            self.assertEqual(len(self.local), expected)
        for _ in range(6):
            self.step("normal", wall=59.8)
        self.assertIn("RESOLVED", self.local[-1])


class Reminders(Base):
    def test_backoff_and_cap(self):
        seen = self.feed("warning", 480)
        self.assertEqual([m - 5 for m in seen], [0, 15, 45, 105, 225, 345, 465])
        self.assertEqual(self.local, self.phone)
        self.assertIn("still", self.local[1])
        self.assertEqual(self.inspect.call_count, 1)

    def test_escalation_bypasses_and_restarts_backoff(self):
        self.feed("warning", 25)  # Opening and the first reminder.
        self.assertEqual(self.feed("critical", 48), [1, 16, 46])
        self.assertEqual(self.inspect.call_count, 2)

    def test_oscillation_is_quiet_until_five_warning_minutes(self):
        self.feed("critical", 2)
        for _ in range(2):
            self.assertEqual(self.feed("warning", 1), [])
            self.assertEqual(self.feed("critical", 2), [])
        self.assertEqual(self.feed("warning", 5), [])
        self.assertEqual(self.feed("critical", 2), [])

        self.setUp()
        self.feed("critical", 2)
        self.assertEqual(self.feed("warning", 6), [])
        self.assertEqual(self.feed("critical", 2), [1])

    def test_reminder_reports_current_severity(self):
        self.feed("critical", 2)
        self.assertEqual(self.feed("warning", 15), [14])
        self.assertIn("WARNING", self.local[-1])

    def test_recovery_resets_and_stays_local(self):
        self.feed("warning", 25)
        self.phone.clear()
        self.assertEqual(self.feed("normal", 5), [])
        self.assertEqual(self.feed("normal", 10), [0])
        self.assertIn("RESOLVED", self.local[-1])
        self.assertEqual(self.phone, [])
        self.assertIsNone(memory.load(self.root))
        self.assertEqual(self.feed("warning", 21), [5, 20])

    def test_brief_normal_keeps_incident(self):
        self.feed("warning", 6)
        self.feed("normal", 5)
        self.assertEqual(self.feed("warning", 9), [])
        self.assertEqual(self.feed("warning", 1), [0])

    def test_interrupted_recovery_keeps_incident(self):
        self.feed("warning", 6)
        self.feed("normal", 4)
        self.step(None)
        self.feed("normal", 4)
        self.assertIsNotNone(memory.load(self.root))

    def test_sleep_needs_fresh_evidence_and_sends_one_reminder(self):
        self.feed("warning", 6)
        self.step("warning", wall=36000, awake=30)
        self.assertEqual(self.feed("warning", 20), [4])

    def test_backward_clock_wait_is_clamped(self):
        self.feed("warning", 6)
        self.step("warning", wall=-86400, awake=60)
        self.assertEqual(memory.load(self.root).noticed, self.now)
        self.assertEqual(self.feed("warning", 16), [14])


class Durability(Base):
    def test_restart_keeps_suppression(self):
        self.feed("critical", 2)
        self.alerts = self.new()
        self.assertEqual(self.feed("critical", 14), [])
        self.assertEqual(self.feed("critical", 1), [0])
        self.assertEqual(memory.load(self.root).step, 1)
        self.alerts = self.new()
        self.assertEqual(self.feed("critical", 31), [29])

    def outage(self, level, count):
        """Feed readings to a restarted watcher that cannot read saved state."""
        self.alerts = self.new()
        with patch.object(memory, "load", side_effect=sqlite3.OperationalError("PRIVATE")):
            return self.feed(level, count)

    def test_temporary_read_failure_keeps_longer_backoff(self):
        memory.save(self.root, memory.Incident("critical", 3, START))
        self.assertEqual(self.outage("critical", 4), [1])
        self.assertEqual(memory.load(self.root), memory.Incident("critical", 3, START))
        self.assertEqual((self.phone, len(self.warnings)), ([], 1))
        number = self.alerts.incident.opened
        # Two hours after the Mac notice at START + 120, not 15 minutes.
        self.step("critical")
        noticed = START + 120
        self.assertEqual(
            memory.load(self.root), memory.Incident("critical", 3, noticed, opened=number)
        )
        self.assertEqual(self.feed("critical", 120), [116])
        self.assertEqual(len(self.phone), 1)

    def test_lower_severity_during_read_failure_keeps_saved_peak(self):
        memory.save(self.root, memory.Incident("critical", 3, START))
        self.outage("critical", 1)
        with patch.object(memory, "load", side_effect=sqlite3.OperationalError):
            self.assertEqual(self.feed("warning", 5), [4])
        self.assertEqual(self.feed("critical", 3), [])
        self.assertEqual(memory.load(self.root).step, 3)

    def test_escalation_during_read_failure_restarts_backoff(self):
        memory.save(self.root, memory.Incident("warning", 3, START))
        self.assertEqual(self.outage("critical", 2), [1])
        number = self.alerts.incident.opened
        self.step("critical")
        noticed = START + 120
        self.assertEqual(
            memory.load(self.root), memory.Incident("critical", 0, noticed, opened=number)
        )

    def test_relief_during_read_failure_rearms_critical(self):
        memory.save(self.root, memory.Incident("critical", 3, START))
        self.assertEqual(self.outage("warning", 6), [5])
        self.assertEqual(self.feed("critical", 2), [1])
        self.assertEqual(len(self.phone), 1)

    def test_relief_after_escalation_during_read_failure_keeps_restarted_backoff(self):
        # Saved critical escalates again only if warning relief came before the new critical.
        for saved, before, expected in (
            ("warning", 0, 0),
            ("critical", 0, 3),
            ("critical", 6, 0),
        ):
            with self.subTest(saved=saved, before=before):
                self.setUp()
                memory.save(self.root, memory.Incident(saved, 3, START))
                self.outage("warning", before)
                opened = self.alerts.incident  # The sixth warning opens an incident.
                with patch.object(memory, "load", side_effect=sqlite3.OperationalError):
                    self.assertEqual(self.feed("critical", 2), [1])
                    noticed = self.now
                    number = (opened or self.alerts.incident).opened
                    self.assertEqual(self.feed("warning", 6), [])
                self.step("warning")
                self.assertEqual(
                    memory.load(self.root),
                    memory.Incident("warning", expected, noticed, number),
                )
                self.assertEqual(self.feed("warning", 8), [] if expected else [7])
                self.assertEqual(self.feed("critical", 2), [1])

    def test_recovery_during_read_failure_closes_saved_incident(self):
        memory.save(self.root, memory.Incident("critical", 3, START))
        self.assertEqual(self.outage("normal", 6), [])
        self.assertIsNone(memory.load(self.root))
        self.assertEqual(self.feed("critical", 2), [1])
        self.assertEqual(len(self.phone), 1)

    def test_reservation_precedes_delivery(self):
        def crash(message):
            self.assertEqual(memory.load(self.root).noticed, self.now)
            raise KeyboardInterrupt

        self.alerts = self.new(notify=crash)
        with self.assertRaises(KeyboardInterrupt):
            self.feed("critical", 2)
        self.alerts = self.new()
        self.assertEqual(self.feed("critical", 14), [])

    def test_failed_write_stops_phone_but_not_local(self):
        with patch.object(memory, "save", side_effect=sqlite3.OperationalError("PRIVATE")):
            self.assertEqual(self.feed("critical", 5), [1])
        self.assertEqual(self.phone, [])
        self.assertEqual(len(self.warnings), 1)
        self.assertNotIn("PRIVATE", self.warnings[0])
        self.step("critical")  # The next sample saves the reservation, without a late send.
        self.assertEqual(memory.load(self.root).severity, "critical")
        self.assertEqual(self.phone, [])
        self.assertEqual(self.feed("critical", 15), [10])
        self.assertEqual(len(self.phone), 1)

    def test_unreadable_state_stops_phone_until_replaced(self):
        for values in (("PRIVATE", 0, START), ("warning", 9, START), ("warning", 0, None)):
            with self.subTest(values=values):
                self.setUp()
                memory.save(self.root, memory.Incident(*values))
                self.assertEqual(self.feed("critical", 2), [1])
                self.assertEqual(self.phone, [])
                self.assertEqual(len(self.warnings), 1)
                self.assertNotIn("PRIVATE", self.warnings[0])
                self.assertEqual(memory.load(self.root).severity, "critical")

    def test_recovery_replaces_unreadable_state_quietly(self):
        memory.save(self.root, memory.Incident("PRIVATE", 0, START))
        self.assertEqual(self.feed("normal", 7), [])
        self.assertIsNone(memory.load(self.root))
        self.feed("critical", 2)
        self.assertEqual(len(self.phone), 1)

    def test_broken_database_still_alerts_locally(self):
        (self.root / health.DB).write_bytes(b"broken")
        self.assertEqual(self.feed("critical", 17), [1, 16])
        self.assertEqual((self.phone, len(self.warnings)), ([], 1))

    def test_alert_write_leaves_readable_history(self):
        self.feed("critical", 2)
        self.assertEqual(health.history(self.root, self.now), ([], []))

    def test_upgrade_from_database_without_incident_table(self):
        with closing(sqlite3.connect(self.root / health.DB)) as db, db:
            db.execute("CREATE TABLE readings(ts INTEGER PRIMARY KEY, cpu REAL, pressure TEXT)")
        self.feed("critical", 2)
        self.assertEqual((len(self.phone), self.warnings), (1, []))


class Delivery(Base):
    def test_three_attempts_then_wait_for_reminder(self):
        notify, publish = Mock(return_value=False), Mock(return_value=False)
        self.alerts = self.new(notify=notify, publish=publish)
        self.feed("critical", 16)
        self.assertEqual((notify.call_count, publish.call_count), (3, 3))
        self.step("critical")
        self.assertEqual((notify.call_count, publish.call_count), (4, 4))
        self.assertEqual(memory.load(self.root).step, 1)

    def test_retry_spacing_increases(self):
        seen = []
        self.alerts = self.new(publish=lambda message: seen.append(self.now) or False)
        self.feed("critical", 16)
        self.assertEqual([(at - START) // 60 for at in seen], [2, 3, 5])

    def test_failed_recovery_notice_is_not_retried(self):
        self.feed("critical", 2)
        self.alerts.notify = notify = Mock(return_value=False)
        self.feed("normal", 12)
        notify.assert_called_once()

    def test_only_failed_channel_retries(self):
        publish = Mock(side_effect=[False, True])
        self.alerts = self.new(publish=publish)
        self.feed("critical", 6)
        self.assertEqual((len(self.local), publish.call_count), (1, 2))

    def test_stale_retries_expire(self):
        def normal():
            self.step("normal")

        def unknown():
            self.step(None)

        def sleep():
            self.step("critical", wall=600, awake=60)

        def restart():
            self.alerts = self.new(publish=publish)

        def lower():
            self.step("warning")

        for interrupt in (normal, unknown, sleep, restart, lower):
            with self.subTest(interrupt=interrupt.__name__):
                self.setUp()
                publish = Mock(return_value=False)
                self.alerts = self.new(publish=publish)
                self.feed("critical", 2)
                interrupt()
                self.feed("critical", 3)
                publish.assert_called_once()

    def test_escalation_replaces_retry(self):
        publish = Mock(return_value=False)
        self.alerts = self.new(publish=publish)
        self.feed("warning", 6)
        self.feed("critical", 6)
        sent = [call.args[0].split()[0] for call in publish.call_args_list]
        self.assertEqual(sent, ["WARNING", "WARNING", "CRITICAL", "CRITICAL", "CRITICAL"])

    def test_phone_is_opt_in(self):
        self.alerts = self.new(ntfy=False)
        self.feed("critical", 20)
        self.assertEqual((len(self.local), self.phone), (2, []))

    def test_unexpected_error_is_contained_and_sanitized(self):
        self.alerts = self.new(notify=Mock(side_effect=RuntimeError("PRIVATE")))
        self.feed("critical", 5)
        self.assertEqual(len(self.warnings), 1)
        self.assertNotIn("PRIVATE", self.warnings[0])


class Contributors(Base):
    def lead(self, *rows):
        return memory.contributor(lambda _: ((path, int(size * GIB)) for path, size in rows))

    def test_helpers_are_combined(self):
        app = "/Applications/Google Chrome.app/Contents/"
        helper = app + "Frameworks/Helper.app/Contents/MacOS/Helper"
        self.assertEqual(
            self.lead((app + "MacOS/Google Chrome", 0.5), *[(helper, 0.5)] * 4, ("/bin/a", 1)),
            memory.BROWSERS,
        )

    def test_uncertain_results_are_generic(self):
        slack = "/Applications/Slack.app/Contents/MacOS/Slack"
        private = "/Users/PRIVATE/Secret.app/Contents/MacOS/Secret"
        for rows in (
            (),
            ((slack, 1.9),),
            ((slack, 3), (private, 2.1)),
            ((private, 20), (slack, 3)),
            (("/Users/PRIVATE/Slack.app.old/tool", 9),),
        ):
            self.assertIsNone(self.lead(*rows))
        self.assertEqual(self.lead((slack, 3), (private, 2)), memory.CHAT)

    def test_failure_and_deadline_are_generic(self):
        self.assertIsNone(memory.contributor(Mock(side_effect=OSError("PRIVATE"))))
        library = self.library(3)
        with (
            patch.object(c, "CDLL", return_value=library),
            patch("time.monotonic", side_effect=[0, 0.5, 1.5]),
        ):
            self.assertIsNone(memory.contributor())

    def test_late_final_lookup_is_generic(self):
        for finished, expected in ((1, memory.CHAT), (1.5, None)):
            with self.subTest(finished=finished):
                clock = [0]
                library = self.library(1)
                read = library.proc_pidpath

                def path(*args, read=read, clock=clock, finished=finished):
                    clock[0] = finished
                    return read(*args)

                library.proc_pidpath = path
                with (
                    patch.object(c, "CDLL", return_value=library),
                    patch("time.monotonic", side_effect=lambda clock=clock: clock[0]),
                ):
                    self.assertEqual(memory.contributor(), expected)

    def test_unreadable_processes_cannot_outlast_the_deadline(self):
        library = self.library(3)
        library.proc_pid_rusage = Mock(return_value=-1)
        with (
            patch.object(c, "CDLL", return_value=library),
            patch("time.monotonic", side_effect=[0, 0.5, 1.5]),
        ):
            self.assertIsNone(memory.contributor())
        library.proc_pid_rusage.assert_called_once()

    def library(self, count):
        paths = {11: b"/Applications/Slack.app/a", 12: b"/bin/other", 13: b"/bin/gone"}

        def pids(buffer, size):
            buffer[:3] = list(paths)
            return count

        def usage(pid, flavor, buffer):
            self.assertEqual((flavor, c.sizeof(buffer)), (0, 96))
            buffer[8], buffer[9] = 99 * GIB, pid * GIB  # Resident size, then footprint.
            return -1 if pid == 13 else 0

        def path(pid, buffer, size):
            buffer.raw = paths[pid].ljust(size, b"\0")
            return len(paths[pid])

        return Mock(proc_listallpids=pids, proc_pid_rusage=usage, proc_pidpath=path)

    def test_native_reader_uses_footprint_and_skips_unreadable(self):
        with patch.object(c, "CDLL", return_value=self.library(3)):
            self.assertEqual(
                list(memory.processes(float("inf"))),
                [("/Applications/Slack.app/a", 11 * GIB), ("/bin/other", 12 * GIB)],
            )
        for count in (-1, 0, memory.MAX_PIDS):
            with (
                patch.object(c, "CDLL", return_value=self.library(count)),
                self.assertRaises(OSError),
            ):
                list(memory.processes(float("inf")))

    def test_no_process_details_leave_the_snapshot(self):
        private = "/Users/PRIVATE/CANARY.app/Contents/MacOS/CANARY"
        for rows in (
            [(private, 9 * GIB)],
            [(private, GIB), ("/Users/PRIVATE/Slack.app/CANARY", 9 * GIB)],
        ):
            self.setUp()
            self.alerts = self.new(inspect=lambda rows=rows: memory.contributor(lambda _: rows))
            with redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()) as out:
                self.feed("critical", 20)
            self.assertEqual(len(self.phone), 2)
            seen = repr((self.local, self.phone, self.warnings)) + err.getvalue() + out.getvalue()
            stored = b"".join(p.read_bytes() for p in self.root.iterdir())
            for secret in ("PRIVATE", "CANARY", "Slack"):
                self.assertNotIn(secret, seen)
                self.assertNotIn(secret.encode(), stored)
        self.assertIn(memory.CHAT, self.phone[0])
        self.assertNotIn(memory.CHAT, self.phone[1])


class Integration(Base):
    def collect(self, sampler, count, **patches):
        for _ in range(count):
            self.now += 60
            self.awake += 60
            with (
                patch.object(health, "ticks", return_value=None),
                patch.object(health, "pressure", return_value="critical"),
                patch.object(health, "battery", return_value=None),
                patch("time.time", return_value=self.now + 0.9),
                patch("time.clock_gettime", return_value=self.awake),
            ):
                sampler.collect(self.root, self.warnings.append)

    def test_sampler_feeds_alerts(self):
        self.collect(health.Sampler(self.alerts), 2)
        self.assertEqual((len(self.local), len(self.phone)), (1, 1))
        self.assertEqual(len(health.history(self.root, self.now)[0]), 2)

    def test_failed_reading_write_does_not_stop_alerts(self):
        with patch.object(health, "save", side_effect=OSError):
            self.collect(health.Sampler(self.alerts), 2)
        self.assertEqual(len(self.local), 1)

    def test_disk_history_outage_pauses_sampling(self):
        samples = [None, sqlite3.OperationalError("full"), None]
        with (
            patch("os.umask"),
            patch.object(monitor, "report"),
            patch.object(monitor.macos, "available", return_value=50 * GIB),
            patch.object(monitor.macos, "important", return_value=None),
            patch.object(monitor.idle.Scheduler, "consider"),
            patch.object(monitor.health.Sampler, "consider") as consider,
            patch.object(monitor.memory, "Alerts") as alerts,
            patch.object(monitor.Monitor, "save", autospec=True) as save,
            patch("time.sleep", side_effect=[None, None, KeyboardInterrupt]),
            self.assertRaises(KeyboardInterrupt),
        ):

            def write(watcher, *args):
                outcome = samples.pop(0)
                if outcome:
                    raise outcome
                watcher.degraded = False

            save.side_effect = write
            monitor.run(self.root, memory_ntfy=True)
        alerts.assert_called_once_with(ntfy=True, mailer=None)
        self.assertEqual(consider.call_count, 2)

    def test_command_line(self):
        self.assertNotIn(b"--memory-ntfy", cli.plist(luna=True, ntfy=True))
        args = plistlib.loads(cli.plist(memory_ntfy=True))["ProgramArguments"]
        self.assertEqual(args[-2:], ["watch", "--memory-ntfy"])
        for flags, expected in (([], False), (["--memory-ntfy"], True)):
            with (
                patch.object(sys, "argv", ["hangar", "watch", *flags]),
                patch.object(cli.signal, "signal"),
                patch.object(monitor, "run") as run,
            ):
                self.assertEqual(cli.main(), 0)
            self.assertEqual(run.call_args.kwargs["memory_ntfy"], expected)
            self.assertFalse(run.call_args.kwargs["luna"])
            self.assertFalse(run.call_args.kwargs["ntfy"])
