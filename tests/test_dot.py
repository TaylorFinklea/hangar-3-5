import base64
import http.client
import io
import json
import plistlib
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from email import message_from_bytes
from pathlib import Path
from unittest.mock import DEFAULT, Mock, patch
from urllib.parse import parse_qs

from hangar import __main__ as cli
from hangar import dot, health, investigations, luna, macos, memory, monitor, phone
from hangar.engine import GIB
from tests.test_memory import START
from tests.test_memory import Base as MemoryBase

HOUR = 3600
ITEMS = {
    "recipient": "dot-canary@example.com",
    "sender": "owner-canary@example.com",
    "client-id": "CANARY-id",
    "client-secret": "CANARY-secret",
    "refresh-token": "1//CANARY-refresh",
}
GRANT = {"access_token": "CANARY-access", "scope": dot.SCOPE, "token_type": "Bearer"}


def rows(root):
    with closing(sqlite3.connect(root / dot.DB)) as db:
        return db.execute("SELECT topic,phase,status FROM emails ORDER BY id").fetchall()


class Transport(unittest.TestCase):
    def setUp(self):
        self.items = dict(ITEMS)
        self.calls = []
        self.run = self.enterContext(patch.object(subprocess, "run", side_effect=self.lookup))
        self.enterContext(patch.object(dot.ssl.SSLContext, "load_verify_locations"))
        self.https = self.enterContext(patch.object(http.client, "HTTPSConnection"))
        self.token, self.mail = Mock(), Mock()
        self.https.side_effect = lambda host, **_: {
            "oauth2.googleapis.com": self.token,
            "gmail.googleapis.com": self.mail,
        }[host]
        self.grant(GRANT)
        self.mail.getresponse.return_value.status = 200

    def lookup(self, args, **options):
        self.calls.append((args, options))
        return Mock(stdout=self.items[args[args.index("-a") + 1]].encode() + b"\n")

    def grant(self, data, status=200):
        reply = self.token.getresponse.return_value
        reply.status = status
        reply.read.return_value = data if isinstance(data, bytes) else json.dumps(data).encode()

    def deliver(self, stop=None, queued=None):
        with redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()) as out:
            outcome = dot.deliver("Subject", "Body", stop, queued)
        self.assertEqual(err.getvalue() + out.getvalue(), "")
        self.assertNotIn("CANARY", repr([args for args, _ in self.calls]))
        self.assertNotIn("example.com", repr([args for args, _ in self.calls]))
        return outcome

    def test_send_only_request(self):
        self.assertEqual(self.deliver(), "accepted")
        method, route, body, _ = self.token.request.call_args.args
        self.assertEqual((method, route), ("POST", "/token"))
        self.assertEqual(
            {k: v[0] for k, v in parse_qs(body).items()},
            {
                "client_id": "CANARY-id",
                "client_secret": "CANARY-secret",
                "refresh_token": "1//CANARY-refresh",
                "grant_type": "refresh_token",
            },
        )
        method, route, body, headers = self.mail.request.call_args.args
        self.assertEqual((method, route), ("POST", "/gmail/v1/users/me/messages/send"))
        self.assertEqual(headers["Authorization"], "Bearer CANARY-access")
        sent = message_from_bytes(base64.urlsafe_b64decode(json.loads(body)["raw"]))
        self.assertEqual((sent["To"], sent["From"]), (ITEMS["recipient"], ITEMS["sender"]))
        self.assertEqual(sent["Subject"], "Subject")
        # A generated Message-ID would contain the host name.
        self.assertEqual(
            set(sent.keys()),
            {
                "From",
                "To",
                "Subject",
                "Date",
                "Content-Type",
                "Content-Transfer-Encoding",
                "MIME-Version",
            },
        )
        self.assertEqual(sent.get_payload().strip(), "Body")
        for call in self.https.call_args_list:
            self.assertEqual(call.kwargs["timeout"], dot.TIMEOUT)
            context = call.kwargs["context"]
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        for _, options in self.calls:
            self.assertEqual(options["timeout"], 3)

    def test_system_trust_store_and_environment(self):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "keys"
            environment = {
                "SSLKEYLOGFILE": str(log),
                "SSL_CERT_FILE": "/missing",
                "HTTPS_PROXY": "http://127.0.0.1:1",
            }
            with patch.dict("os.environ", environment):
                dot.connect("gmail.googleapis.com")
            self.assertFalse(log.exists())
        dot.ssl.SSLContext.load_verify_locations.assert_called_with("/etc/ssl/cert.pem")
        self.https.assert_called_once()
        self.assertEqual(self.https.call_args.args, ("gmail.googleapis.com",))
        self.mail.set_tunnel.assert_not_called()

    def test_invalid_keychain_items_stop_before_network(self):
        for account, value in (
            ("recipient", "a@example.com, b@example.com"),
            ("recipient", "a@example.com\nBcc: b@example.com"),
            ("sender", "Name <a@example.com>"),
            ("refresh-token", ""),
            ("client-secret", "has space"),
        ):
            with self.subTest(account=account, value=value):
                self.items = ITEMS | {account: value}
                self.assertEqual(self.deliver(), "keychain")
        for error in (OSError("CANARY"), subprocess.TimeoutExpired("CANARY", 3)):
            self.run.side_effect = error
            self.assertEqual(self.deliver(), "keychain")
        self.https.assert_not_called()

    def test_authorization_failures_never_send(self):
        for data, status in (
            (GRANT, 302),
            ({"error": "invalid_grant"}, 400),
            (GRANT | {"scope": dot.SCOPE + " https://mail.google.com/"}, 200),
            ({"access_token": "x"}, 200),
            (GRANT | {"access_token": "bad\r\nheader"}, 200),
            (b"[]", 200),
            (b"CANARY", 200),
            (b"x" * 65537, 200),
        ):
            with self.subTest(data=data[:20] if isinstance(data, bytes) else data, status=status):
                self.grant(data, status)
                self.assertEqual(self.deliver(), "authorization")
        self.token.connect.side_effect = OSError("CANARY")
        self.assertEqual(self.deliver(), "authorization")
        self.mail.connect.assert_not_called()
        self.mail.request.assert_not_called()

    def test_failure_before_or_after_the_send_request(self):
        self.mail.connect.side_effect = ssl.SSLCertVerificationError("CANARY")
        self.assertEqual(self.deliver(), "connection")
        self.mail.request.assert_not_called()
        self.mail.connect.side_effect = None
        for error in (TimeoutError("CANARY"), http.client.RemoteDisconnected("CANARY")):
            self.mail.getresponse.side_effect = error
            self.assertEqual(self.deliver(), "unconfirmed")
        self.mail.getresponse.side_effect = None
        for status, expected in (
            (302, "rejected"),
            (403, "rejected"),
            (429, "rejected"),
            (500, "unconfirmed"),
            (204, "unconfirmed"),
        ):
            self.mail.getresponse.return_value.status = status
            self.assertEqual(self.deliver(), expected)
        self.assertNotIn("rejected", dot.UNSENT)
        self.assertNotIn("unconfirmed", dot.UNSENT)

    def test_shutdown_stops_before_the_send_request(self):
        stop = threading.Event()
        self.mail.connect.side_effect = stop.set
        self.assertEqual(self.deliver(stop), "cancelled")
        self.mail.request.assert_not_called()
        self.assertEqual(self.deliver(stop), "cancelled")
        self.token.request.assert_called_once()

    def test_sleep_during_any_step_expires_before_the_send_request(self):
        clock = self.enterContext(patch.object(dot, "time"))

        def sleep(*args, **options):
            clock.time.return_value = START + dot.EXPIRY + 1
            return DEFAULT

        def lookup(*args, **options):
            sleep()
            return self.lookup(*args, **options)

        for name, step, effect in (
            ("keychain", self.run, lookup),
            ("authorization", self.token.getresponse, sleep),
            ("connection", self.mail.connect, sleep),
        ):
            with self.subTest(step=name):
                clock.time.return_value = START
                before, step.side_effect = step.side_effect, effect
                self.assertEqual(self.deliver(queued=START), "expired")
                step.side_effect = before
        self.mail.request.assert_not_called()
        self.assertNotIn("expired", dot.UNSENT)
        clock.time.return_value = START + dot.EXPIRY
        self.assertEqual(self.deliver(queued=START), "accepted")


class Mail:
    """Record emails from a real worker and ledger, without a transport."""

    def start(self):
        self.sent, self.logs, self.outcomes = [], [], []
        self.wall, self.delay = START, 0
        self.enterContext(patch.object(dot, "time", Mock(time=lambda: self.wall)))
        self.enterContext(patch.object(dot, "DELAYS", (0, 0, 0)))
        self.mailer = self.restart()

    def restart(self):
        mailer = dot.Mailer(self.root, self.logs.append, self.accept)
        self.addCleanup(mailer.close)
        return mailer

    def accept(self, subject, text, stop, queued):
        self.sent.append((subject, text))
        self.wall += self.delay
        return self.outcomes.pop(0) if self.outcomes else "accepted"

    def titles(self):
        self.mailer.jobs.join()
        return [subject.removeprefix("Hangar 3-5: ").split(" [")[0] for subject, _ in self.sent]


class MailCase(Mail, unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.start()


class Limits(MailCase):
    opened = START

    def mail(self, severity, hours, *, opening=False, **options):
        """Report whether this memory notice was emailed."""
        self.mailer.jobs.join()
        before = len(self.sent)
        self.wall = START + hours * HOUR
        if opening:
            self.opened = int(self.wall)
        self.mailer.memory(self.opened, severity, self.wall, **options)
        self.mailer.jobs.join()
        return len(self.sent) > before

    def test_one_routine_email_per_day(self):
        self.assertTrue(self.mail("warning", 0, opening=True))
        self.assertFalse(self.mail("warning", 0.25, reminder=True))
        self.assertFalse(self.mail("warning", 23.9, reminder=True))
        self.assertTrue(self.mail("warning", 24, reminder=True))
        self.assertFalse(self.mail("warning", 26, reminder=True))
        self.assertIn("still warning", self.sent[1][0])
        incidents = {subject.split("[")[1] for subject, _ in self.sent}
        self.assertEqual(incidents, {f"memory-{START}]"})

    def test_one_critical_bypass_per_day(self):
        self.assertTrue(self.mail("warning", 0, opening=True))
        self.assertTrue(self.mail("critical", 1))
        self.assertFalse(self.mail("critical", 2, reminder=True))
        self.assertFalse(self.mail("warning", 24.5, reminder=True))
        self.assertTrue(self.mail("warning", 25, reminder=True))
        self.assertTrue(self.mail("critical", 25.5))

    def test_critical_opening_uses_the_bypass(self):
        self.assertTrue(self.mail("critical", 0, opening=True))
        self.assertFalse(self.mail("critical", 23))
        self.assertTrue(self.mail("critical", 24, reminder=True))

    def test_flapping_and_restarts_stay_within_four_a_day(self):
        times = []
        for step in range(400):
            hours = step / 4
            level = ("warning", "critical", "resolved")[step % 3]
            if self.mail(level, hours, opening=level == "warning"):
                times.append(hours)
            if step % 40 == 0:
                self.mailer.close()
                self.mailer = self.restart()
        for start in times:
            self.assertLessEqual(sum(start <= t < start + 24 for t in times), 4)
        self.assertGreater(len(times), 8)

    def test_fifth_email_in_a_day_is_dropped(self):
        self.assertTrue(self.mail("warning", 0, opening=True))
        self.assertTrue(self.mail("resolved", 20))
        self.assertTrue(self.mail("warning", 24, opening=True))
        self.assertTrue(self.mail("resolved", 25))
        self.assertTrue(self.mail("critical", 26, opening=True))
        self.assertFalse(self.mail("resolved", 27))
        self.assertTrue(self.mail("critical", 50, opening=True))
        self.assertIn(f"memory-{START + 50 * HOUR}", self.sent[-1][0])

    def test_recovery_only_follows_an_accepted_email(self):
        self.assertFalse(self.mail("resolved", 0))
        for outcome in ("connection", "rejected", "unconfirmed", "accepted"):
            with self.subTest(outcome=outcome):
                (self.root / dot.DB).unlink(missing_ok=True)
                self.outcomes = [outcome] * (3 if outcome == "connection" else 1)
                self.mail("warning", 0, opening=True)
                self.assertEqual(self.mail("resolved", 1), outcome == "accepted")
                self.assertFalse(self.mail("resolved", 2))
        # Limits hold a new incident within the day, so its recovery is quiet too.
        self.assertFalse(self.mail("warning", 3, opening=True))
        self.assertFalse(self.mail("resolved", 4))

    def test_backward_clock_waits_at_most_a_day(self):
        self.assertTrue(self.mail("warning", 1000, opening=True))
        self.assertFalse(self.mail("warning", 0, reminder=True))
        self.assertFalse(self.mail("warning", 23, reminder=True))
        self.assertTrue(self.mail("warning", 24, reminder=True))

    def test_failed_email_frees_its_slot_but_an_uncertain_one_does_not(self):
        self.outcomes = ["keychain", "authorization", "connection"]
        self.assertTrue(self.mail("warning", 0, opening=True))
        self.assertEqual(len(self.sent), 3)
        self.outcomes = ["unconfirmed"]
        self.assertTrue(self.mail("warning", 0.25, reminder=True))
        self.assertEqual(len(self.sent), 4)
        self.assertFalse(self.mail("warning", 0.5, reminder=True))

    def test_limits_run_from_delivery_not_detection(self):
        self.delay = 70
        self.assertTrue(self.mail("critical", 0, opening=True))
        self.delay = 0
        self.assertFalse(self.mail("critical", 24, reminder=True))
        self.assertFalse(self.mail("critical", 24 + 69 / HOUR, reminder=True))
        self.assertTrue(self.mail("critical", 24 + 70 / HOUR, reminder=True))

    def test_uncertain_delivery_also_counts_from_completion(self):
        self.delay, self.outcomes = 70, ["unconfirmed"]
        self.assertTrue(self.mail("critical", 0, opening=True))
        self.assertFalse(self.mail("critical", 24, reminder=True))
        self.assertTrue(self.mail("critical", 25, reminder=True))

    def test_late_investigation_does_not_shorten_memory_limits(self):
        self.assertTrue(self.mail("critical", 2 / 60, opening=True))
        self.wall = START + 3 * 60
        self.mailer.investigation(START, "opening", 5 * GIB, START, None)
        self.mailer.jobs.join()
        self.assertEqual(len(self.sent), 2)
        self.assertFalse(self.mail("critical", 24 + 1 / 60, reminder=True))
        self.assertTrue(self.mail("critical", 24 + 2 / 60, reminder=True))

    def test_clock_correction_stays_within_its_topic(self):
        self.assertTrue(self.mail("critical", 5, opening=True))
        self.wall = START
        self.mailer.disk(START, "critical", "below 10 GiB", GIB, START)
        self.mailer.jobs.join()
        with closing(sqlite3.connect(self.root / dot.DB)) as db:
            times = dict(db.execute("SELECT topic, ts FROM emails"))
        self.assertEqual(times, {"memory": START + 5 * HOUR, "disk": START})

    def test_crash_counts_from_the_latest_possible_delivery(self):
        self.mailer.send = Mock(side_effect=RuntimeError("CANARY"))
        self.mail("critical", 0, opening=True)
        self.mailer.send = self.accept
        self.assertFalse(self.mail("critical", 24, reminder=True))
        self.assertFalse(self.mail("resolved", 24.01))
        self.assertTrue(self.mail("critical", 24 + (dot.HOLD + 60) / HOUR, opening=True))

    def test_unsaved_outcome_keeps_the_reservation(self):
        with patch.object(dot, "finish", side_effect=sqlite3.OperationalError("CANARY")):
            self.assertTrue(self.mail("critical", 0, opening=True))
        self.assertEqual(rows(self.root), [("memory", "critical", "reserved")])
        self.assertFalse(self.mail("critical", 24, reminder=True))
        self.assertNotIn("CANARY", repr(self.logs))

    def test_suppressed_opening_keeps_its_incident_number(self):
        self.assertTrue(self.mail("warning", 0, opening=True))
        self.assertTrue(self.mail("resolved", 1))
        self.assertFalse(self.mail("warning", 3, opening=True))
        self.mailer.close()
        self.mailer = self.restart()
        self.assertFalse(self.mail("warning", 23, reminder=True))
        self.assertTrue(self.mail("warning", 24, reminder=True))
        self.assertIn(f"still warning [memory-{START + 3 * HOUR}]", self.sent[-1][0])
        self.assertTrue(self.mail("resolved", 25))
        self.assertIn(f"[memory-{START + 3 * HOUR}]", self.sent[-1][0])

    def fill(self, topic, count, hours):
        with closing(sqlite3.connect(self.root / dot.DB)) as db, db:
            db.executemany(
                "INSERT INTO emails(topic,incident,phase,ts,status) VALUES (?,?,?,?,?)",
                [(topic, i, "critical", START + hours * HOUR, "accepted") for i in range(count)],
            )

    def test_disk_flapping_never_evicts_memory_limits(self):
        self.assertTrue(self.mail("critical", 0, opening=True))
        for index in range(600):
            self.mailer.disk(START + index, "critical", "below 10 GiB", GIB, START)
            self.mailer.jobs.join()
        self.assertFalse(self.mail("critical", 23, reminder=True))
        self.assertTrue(self.mail("resolved", 23.5))

    def test_pruning_keeps_the_day_and_the_current_incident(self):
        def disk(opened, level):
            self.mailer.disk(opened, level, "below 10 GiB", GIB, START)
            self.mailer.jobs.join()

        disk(START, "critical")
        self.fill("disk", 300, 1)  # Old by hour 48.
        self.fill("disk", 600, 47)
        self.wall = START + 48 * HOUR
        disk(START, "critical")
        self.assertEqual(len(self.sent), 1)
        disk(START, "resolved")
        self.assertEqual(self.sent[-1][0], f"Hangar 3-5: Disk space recovered [disk-{START}]")
        # The incident's own two records and the 600 from the past day.
        self.assertEqual(len(rows(self.root)), 602)

    def test_damaged_record_never_lifts_a_limit(self):
        self.assertTrue(self.mail("critical", 0, opening=True))
        for column, value in (
            ("topic", "CANARY"),
            ("topic", None),
            ("phase", "high"),
            ("phase", "investigation-critical"),
        ):
            with self.subTest(column=column, value=value):
                with closing(sqlite3.connect(self.root / dot.DB)) as db:
                    (before,) = db.execute(f"SELECT {column} FROM emails").fetchone()
                    with db:
                        db.execute(f"UPDATE emails SET {column}=?", (value,))
                    self.logs.clear()
                    self.assertFalse(self.mail("critical", 1, reminder=True))
                    self.assertFalse(self.mail("warning", 1, opening=True))
                    # The damaged record could be of either kind.
                    self.mailer.disk(START, "critical", "below 10 GiB", GIB, START)
                    self.mailer.jobs.join()
                    self.assertEqual((len(self.sent), len(self.logs)), (1, 3))
                    self.assertNotIn("CANARY", repr(self.logs))
                    with db:
                        db.execute(f"UPDATE emails SET {column}=?", (before,))

    def test_incident_number_range_depends_on_the_topic(self):
        for topic, limit in (("disk", 2**35), ("memory", 2**63)):
            for number, expected in ((-1, False), (0, True), (limit - 1, True), (limit, False)):
                with self.subTest(topic=topic, number=number):
                    checked = dot.valid(topic, number, "critical", float(START), "accepted")
                    self.assertEqual(checked, expected)

    def test_damaged_record_is_never_rendered(self):
        self.assertTrue(self.mail("warning", 0, opening=True))
        for column, value in (
            ("incident", "CANARY\r\nBcc: x"),
            ("incident", -1),
            ("incident", 1.5),
            ("incident", None),
            ("phase", "CANARY"),
            ("ts", "CANARY"),
            ("ts", None),
            ("status", "CANARY"),
        ):
            with self.subTest(column=column, value=value):
                with closing(sqlite3.connect(self.root / dot.DB)) as db:
                    (before,) = db.execute(f"SELECT {column} FROM emails").fetchone()
                    with db:
                        db.execute(f"UPDATE emails SET {column}=?", (value,))
                    self.logs.clear()
                    for severity in ("critical", "resolved"):
                        self.assertFalse(self.mail(severity, 30))
                    self.assertEqual(len(self.logs), 2)
                    self.assertNotIn("CANARY", repr((self.logs, self.sent)))
                    with db:
                        db.execute(f"UPDATE emails SET {column}=?", (before,))
        self.mailer.disk("CANARY", "critical", "below 10 GiB", GIB, START)
        self.mailer.jobs.join()
        self.assertNotIn("CANARY", repr((self.logs, self.sent)))
        self.assertTrue(self.mail("warning", 30, reminder=True))


class Worker(MailCase):
    def opening(self, opened=START, free=8.44):
        self.mailer.disk(opened, "critical", "below 10 GiB", int(free * GIB), opened)
        self.mailer.jobs.join()

    def test_reservation_precedes_delivery(self):
        def crash(subject, text, stop, queued):
            self.sent.append(subject)
            self.assertEqual(rows(self.root), [("disk", "critical", "reserved")])
            raise RuntimeError("CANARY")

        self.mailer.send = crash
        self.opening()
        self.mailer.close()
        self.mailer = self.restart()
        self.opening()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(rows(self.root), [("disk", "critical", "reserved")])
        self.assertNotIn("CANARY", repr(self.logs))

    def test_retry_only_when_nothing_was_sent(self):
        for index, (outcomes, attempts, status) in enumerate(
            (
                (["connection", "accepted"], 2, "accepted"),
                (["keychain"] * 3, 3, "failed"),
                (["unconfirmed"], 1, "reserved"),
                (["connection", "unconfirmed"], 2, "reserved"),
                (["rejected"], 1, "reserved"),
            )
        ):
            with self.subTest(outcomes=outcomes):
                self.sent.clear()
                self.logs.clear()
                self.outcomes = list(outcomes)
                self.opening(START + index)
                self.assertEqual(len(self.sent), attempts)
                self.assertEqual(rows(self.root)[-1][2], status)
                self.assertEqual(len(self.logs), status != "accepted")

    def test_unavailable_state_skips_email(self):
        (self.root / dot.DB).write_bytes(b"CANARY" * 200)
        self.opening()
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.logs), 1)
        self.assertNotIn("CANARY", self.logs[0])

    def test_old_alert_expires_instead_of_retrying(self):
        self.outcomes = ["connection"] * 3
        self.delay = dot.EXPIRY + 1
        self.opening()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(rows(self.root)[-1][2], "failed")
        self.assertIn("too old", self.logs[0])

    def test_slow_delivery_never_blocks_callers_and_shutdown_discards(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow(subject, text, stop, queued):
            self.sent.append(subject)
            entered.set()
            release.wait(5)
            return "connection"

        self.mailer.send = slow
        started = time.monotonic()
        for index in range(12):
            self.mailer.disk(START + index, "critical", "below 10 GiB", GIB, START)
            if not index:
                self.assertTrue(entered.wait(2))
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(self.logs, ["Dot email busy. Skipped this update."] * 3)
        self.mailer.stop.set()
        release.set()
        self.mailer.close()
        self.assertFalse(self.mailer.worker.is_alive())
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(rows(self.root), [("disk", "critical", "failed")])

    def test_message_is_rounded_fixed_and_correlated(self):
        self.opening()
        subject, text = self.sent[0]
        self.assertEqual(subject, f"Hangar 3-5: Disk space critical [disk-{START}]")
        self.assertTrue(text.startswith(dot.INTRO))
        for part in (
            "8.4 GiB",
            "below 10 GiB",
            "Save your work",
            "1970-01-12 13:46 UTC",
            subject[-13:-1],
        ):
            self.assertIn(part, text)
        self.assertTrue(text.isascii())
        self.mailer.disk(START + 1, "warning", "CANARY /Users/CANARY", GIB, START)
        self.mailer.memory(START, "warning", START, "CANARY")
        self.mailer.memory(START, "critical", START, memory.BROWSERS)
        self.mailer.jobs.join()
        self.assertNotIn("CANARY", repr((self.sent, self.logs)))
        self.assertEqual(len(self.sent), 3)
        self.assertIn(memory.GENERIC, self.sent[1][1])
        self.assertIn(memory.ADVICE[memory.BROWSERS], self.sent[2][1])


class Disk(MailCase):
    def setUp(self):
        super().setUp()
        self.local = []
        self.minute = 0
        self.agent = self.watch()

    def watch(self):
        return monitor.Monitor(self.root, self.local.append, mailer=self.mailer)

    def feed(self, gib, count=1):
        for _ in range(count):
            self.wall = START + self.minute * 60
            self.agent.tick(self.wall, int(gib * GIB), lambda: None)
            self.mailer.jobs.join()
            self.minute += 1

    def test_each_transition_once_across_restarts(self):
        self.feed(34, 16)
        opened = self.agent.state.opened
        self.feed(19, 6)
        self.agent = self.watch()
        self.feed(8, 3)
        self.agent = self.watch()
        self.feed(50, 12)
        self.assertEqual(
            self.titles(),
            [
                "Disk space warning",
                "Disk space high",
                "Disk space critical",
                "Disk space recovered",
            ],
        )
        self.assertEqual({s.split("[")[1] for s, _ in self.sent}, {f"disk-{opened}]"})
        self.assertEqual(len(self.local), 4)
        self.feed(8)
        self.assertEqual(self.titles()[-1], "Disk space critical")
        self.assertNotIn(f"disk-{opened}]", self.sent[-1][0])

    def test_recovery_keeps_the_opening_id(self):
        self.agent.mailer = Mock()
        self.feed(8)
        opened = self.agent.state.opened
        self.feed(50, 6)
        self.assertIsNone(self.agent.state.opened)
        calls = [call.args[:2] for call in self.agent.mailer.disk.call_args_list]
        self.assertEqual(calls, [(opened, "critical"), (opened, "resolved")])

    def test_rapid_loss(self):
        self.feed(80, 60)
        self.feed(60)
        self.assertEqual(self.titles(), ["Disk space warning"])
        self.assertIn("lost over 15 GiB in an hour", self.sent[0][1])

    def test_recovery_needs_an_accepted_email(self):
        self.outcomes = ["unconfirmed"]
        self.feed(8)
        self.feed(50, 6)
        self.assertEqual(self.titles(), ["Disk space critical"])
        self.assertIn("RESOLVED", self.local[-1])

    def test_unsaved_or_unreadable_state_skips_email(self):
        with (
            patch.object(self.agent, "save", side_effect=sqlite3.OperationalError),
            patch.object(monitor, "report"),
        ):
            self.feed(8)
        self.assertEqual(self.titles(), [])
        (self.root / "health.sqlite3").write_bytes(b"")
        self.agent = self.watch()
        self.feed(8)
        self.assertTrue(self.agent.state.investigation_hold)
        self.feed(50, 6)
        self.assertEqual(self.titles(), [])
        self.feed(8)
        self.assertEqual(self.titles(), ["Disk space critical"])
        self.assertEqual(len(self.local), 4)

    def test_failed_mac_notice_does_not_repeat_the_email(self):
        self.agent.notify = Mock(return_value=False)
        with patch.object(monitor, "report"):
            self.feed(8, 3)
        self.assertEqual(self.agent.notify.call_count, 3)
        self.assertEqual(self.titles(), ["Disk space critical"])


class Luna(MailCase):
    def setUp(self):
        super().setUp()
        self.local = []
        self.investigator = investigations.Investigator(
            self.root, self.logs.append, self.local.append, mailer=self.mailer
        )
        self.addCleanup(self.investigator.close)
        self.state = monitor.State()
        self.state.observe(int(time.time()), 5 * GIB)
        self.enterContext(patch.object(macos, "available", return_value=40 * GIB))
        self.ask = self.enterContext(
            patch.object(luna, "investigate", return_value=["pause_writes", "compare_history"])
        )
        self.phone = self.enterContext(patch.object(phone, "publish"))

    def test_one_update_with_validated_advice(self):
        self.investigator.handle(self.state, "opening")
        self.investigator.handle(self.state, "opening")
        self.assertEqual(self.titles(), ["Disk investigation ready"])
        self.assertIn("Pause optional large downloads", self.sent[0][1])
        self.assertIn("5.0 GiB", self.sent[0][1])
        self.phone.assert_not_called()
        self.investigator.handle(self.state, "critical")
        self.assertEqual(len(self.titles()), 2)

    def test_failures_use_fixed_text(self):
        self.ask.return_value = ["CANARY"]
        self.investigator.handle(self.state, "opening")
        self.ask.return_value = ["pause_writes"]
        with (
            patch.object(investigations, "finish", side_effect=sqlite3.OperationalError),
            self.assertRaises(sqlite3.OperationalError),
        ):
            self.investigator.handle(self.state, "critical")
        self.assertEqual(self.titles(), ["Disk investigation unavailable"] * 2)
        self.assertNotIn("CANARY", repr((self.sent, self.logs)))

    def test_interrupted_or_cancelled_is_quiet(self):
        with patch.object(investigations.evidence, "build", side_effect=self.interrupt):
            self.investigator.handle(self.state, "opening")

        def cancel(packet, stop):
            stop.set()
            raise luna.Unavailable("cancelled")

        self.ask.side_effect = cancel
        self.investigator.handle(self.state, "critical")
        self.assertEqual(self.titles(), [])

    def interrupt(self, *args, **kwargs):
        raise investigations.inventory.Interrupted


class Memory(Mail, MemoryBase):
    def setUp(self):
        super().setUp()
        self.start()
        self.alerts = self.new()

    def new(self, **options):
        return super().new(**({"mailer": getattr(self, "mailer", None)} | options))

    def step(self, level, *, wall=60, awake=None):
        self.wall = self.now + wall
        super().step(level, wall=wall, awake=awake)
        self.mailer.jobs.join()

    def test_backoff_uses_existing_reminders_and_leaves_other_channels(self):
        seen = self.feed("warning", 1600)
        self.assertEqual(len(self.local), len(seen))
        self.assertEqual(self.local, self.phone)
        self.assertEqual(
            self.titles(), ["Memory pressure warning", "Memory pressure still warning"]
        )
        # The first two-hour reminder at least a day after the opening.
        self.assertEqual(rows(self.root), [("memory", "warning", "accepted")] * 2)
        self.assertIn(1545, [minute - 5 for minute in seen])
        self.assertIn("1970-01-13 15:37 UTC", self.sent[1][1])

    def test_escalation_recovery_and_restart(self):
        self.feed("warning", 6)
        self.feed("critical", 2)
        self.alerts = self.new()
        self.feed("normal", 12)
        self.assertEqual(
            self.titles(),
            ["Memory pressure warning", "Memory pressure critical", "Memory pressure recovered"],
        )
        self.assertEqual(len({s.split("[")[1] for s, _ in self.sent}), 1)
        for _ in range(10):  # Flapping within the day.
            self.feed("critical", 3)
            self.feed("normal", 7)
            self.alerts = self.new()
        self.assertEqual(len(self.titles()), 3)
        self.assertEqual(len(self.phone), 12)

    def test_untrusted_state_waits_for_a_reminder(self):
        with patch.object(memory, "save", side_effect=sqlite3.OperationalError):
            self.feed("critical", 5)
        self.assertEqual(self.titles(), [])
        self.feed("critical", 13)
        self.assertEqual(self.titles(), ["Memory pressure still critical"])

    def test_recovery_waits_until_it_is_saved(self):
        self.feed("critical", 2)
        with patch.object(memory, "save", side_effect=sqlite3.OperationalError):
            self.feed("normal", 12)
        self.assertEqual(self.titles(), ["Memory pressure critical"])
        self.assertIn("RESOLVED", self.local[-1])
        self.feed("normal", 3)
        self.assertEqual(self.titles(), ["Memory pressure critical", "Memory pressure recovered"])
        self.assertIsNone(memory.load(self.root))

    def test_restart_before_recovery_is_saved_stays_one_incident(self):
        self.feed("critical", 2)
        with patch.object(memory, "save", side_effect=sqlite3.OperationalError):
            self.feed("normal", 12)
        self.alerts = self.new()
        self.feed("critical", 20)
        self.assertEqual(self.titles(), ["Memory pressure critical"])
        self.feed("normal", 6)
        self.assertEqual(self.titles(), ["Memory pressure critical", "Memory pressure recovered"])

    def test_renewed_pressure_drops_an_unsaved_recovery(self):
        # Brief pressure opens nothing. Longer pressure opens an incident the limits hold back.
        for level, unsaved, saved in (
            ("warning", 0, 1),
            ("warning", 1, 0),
            ("critical", 0, 3),
            ("critical", 2, 3),
        ):
            with self.subTest(level=level, unsaved=unsaved, saved=saved):
                self.setUp()
                self.feed("critical", 2)
                with patch.object(memory, "save", side_effect=sqlite3.OperationalError):
                    self.feed("normal", 7)
                    self.feed(level, unsaved)
                self.feed(level, saved)
                self.feed("normal", 12)
                self.assertEqual(self.titles(), ["Memory pressure critical"])
                self.assertIsNone(memory.load(self.root))

    def test_opting_out_never_moves_a_recovery_to_another_incident(self):
        self.feed("critical", 2)
        self.alerts = self.new(mailer=None)
        self.feed("normal", 7)
        self.feed("critical", 3)
        self.alerts = self.new()
        self.feed("normal", 7)
        self.assertEqual(self.titles(), ["Memory pressure critical"])
        self.assertEqual(len(self.local), 4)

    def test_repeated_opening_time_never_moves_a_recovery_to_another_incident(self):
        self.feed("critical", 2)
        first = memory.load(self.root)
        self.alerts = self.new(mailer=None)
        self.feed("normal", 7)
        self.step("normal", wall=START - self.now, awake=60)  # The clock moves back.
        self.feed("critical", 2)
        second = memory.load(self.root)
        self.assertEqual(second.noticed, first.noticed)
        self.alerts = self.new()
        self.feed("normal", 7)
        self.assertEqual(self.titles(), ["Memory pressure critical"])
        self.assertEqual(len(self.local), 4)
        self.assertNotEqual(second.opened, first.opened)

    def test_older_version_never_moves_a_recovery_to_another_incident(self):
        self.feed("critical", 2)
        first = memory.load(self.root)
        # The older version closes this incident, then opens another at the same clock second.
        # It replaces memory_incident and does not know about memory_identity.
        for incident in (None, first):
            with closing(sqlite3.connect(self.root / health.DB)) as db, db:
                db.execute("DELETE FROM memory_incident")
                if incident:
                    db.execute(
                        "INSERT INTO memory_incident VALUES (1,?,?,?)",
                        (incident.severity, incident.step, incident.noticed),
                    )
        second = memory.load(self.root)
        self.assertEqual(second.noticed, first.noticed)
        self.assertIsNone(second.opened)
        self.alerts = self.new()
        self.feed("normal", 7)
        self.assertEqual(self.titles(), ["Memory pressure critical"])
        self.assertIn("RESOLVED", self.local[-1])

    def test_full_range_of_incident_numbers(self):
        for number in (0, 2**63 - 1):
            with self.subTest(number=number):
                self.setUp()
                with patch.object(memory.secrets, "randbits", return_value=number):
                    self.feed("critical", 2)
                self.alerts = self.new()
                self.feed("normal", 7)
                self.assertEqual([s.split("[")[1] for s, _ in self.sent], [f"memory-{number}]"] * 2)

    def test_incident_number_survives_escalation_while_opted_out(self):
        self.feed("warning", 6)
        opened = memory.load(self.root).opened
        self.alerts = self.new(mailer=None)
        self.feed("critical", 20)  # Escalation and a reminder.
        self.alerts = self.new()
        self.feed("normal", 7)
        self.assertEqual(self.titles(), ["Memory pressure warning", "Memory pressure recovered"])
        self.assertEqual({s.split("[")[1] for s, _ in self.sent}, {f"memory-{opened}]"})

    def test_incident_number_survives_a_temporary_read_failure(self):
        self.feed("warning", 6)
        self.alerts = self.new()
        with patch.object(memory, "load", side_effect=sqlite3.OperationalError):
            self.feed("critical", 2)
        self.feed("critical", 1)
        self.feed("normal", 7)
        self.assertEqual(self.titles(), ["Memory pressure warning", "Memory pressure recovered"])
        self.assertEqual(len({s.split("[")[1] for s, _ in self.sent}), 1)

    def test_stale_or_damaged_incident_number_is_not_used(self):
        # Rows that disagree or hold bad values never name an incident.
        for change, recovers in (
            ("SELECT 1", True),
            ("UPDATE memory_incident SET severity='warning'", True),
            ("UPDATE memory_incident SET noticed=noticed+600", False),
            ("DROP TABLE memory_identity", False),
            ("DELETE FROM memory_identity", False),
            ("UPDATE memory_identity SET opened='CANARY'", False),
            ("UPDATE memory_identity SET opened=-1", False),
        ):
            with self.subTest(change=change):
                self.setUp()
                self.feed("critical", 2)
                with closing(sqlite3.connect(self.root / health.DB)) as db, db:
                    db.execute(change)
                self.alerts = self.new()
                self.feed("normal", 7)
                self.assertEqual(len(self.titles()), 1 + recovers)
                self.assertEqual((len(self.local), self.warnings, self.logs), (2, [], []))

    def test_unreadable_state_never_emails_recovery(self):
        self.feed("critical", 2)
        (self.root / health.DB).write_bytes(b"broken" * 200)
        self.alerts = self.new()
        self.feed("normal", 12)
        self.assertEqual(self.titles(), ["Memory pressure critical"])
        (self.root / health.DB).unlink()
        self.feed("normal", 1)
        self.assertEqual(self.titles(), ["Memory pressure critical"])

    def test_works_without_ntfy(self):
        self.alerts = self.new(ntfy=False)
        self.feed("critical", 2)
        self.assertEqual((self.phone, len(self.titles())), ([], 1))


class CommandLine(unittest.TestCase):
    def call(self, *flags):
        with (
            patch.object(sys, "argv", ["hangar", *flags]),
            redirect_stdout(io.StringIO()) as out,
            redirect_stderr(io.StringIO()) as err,
        ):
            return cli.main(), out.getvalue(), err.getvalue()

    def test_opt_in_and_independent(self):
        self.assertNotIn(b"--dot-email", cli.plist(luna=True, ntfy=True, memory_ntfy=True))
        args = plistlib.loads(cli.plist(dot_email=True))["ProgramArguments"]
        self.assertEqual(args[-2:], ["watch", "--dot-email"])
        for flags in ([], ["--dot-email"]):
            with patch.object(cli.signal, "signal"), patch.object(monitor, "run") as run:
                self.assertEqual(self.call("watch", *flags)[0], 0)
            options = run.call_args.kwargs
            self.assertEqual(options.pop("dot_email"), bool(flags))
            self.assertFalse(any(options.values()))

    def test_test_notification(self):
        for outcome, code in (("accepted", 0), ("keychain", 1), ("unconfirmed", 1)):
            with (
                patch.object(dot, "deliver", return_value=outcome) as send,
                patch.object(phone, "publish", return_value=True) as publish,
                patch.object(macos, "notify") as notify,
            ):
                self.assertEqual(self.call("test-notification", "--dot-email")[0], code)
                send.assert_called_once()
                self.assertIn("Test", send.call_args.args[0])
                publish.assert_not_called()
                self.assertEqual(self.call("test-notification", "--dot-email", "--ntfy")[0], code)
                publish.assert_called_once()
                notify.assert_not_called()

    def test_watcher_starts_one_mailer_only_when_asked(self):
        for enabled in (False, True):
            with (
                tempfile.TemporaryDirectory() as folder,
                patch("os.umask"),
                patch.object(monitor.dot, "Mailer") as mailer,
                patch.object(monitor.macos, "available", return_value=5 * GIB),
                patch.object(monitor.macos, "important", return_value=None),
                patch.object(macos.subprocess, "run"),  # No real banner.
                patch.object(monitor.idle.Scheduler, "consider"),
                patch.object(monitor.health.Sampler, "consider"),
                patch("time.sleep", side_effect=KeyboardInterrupt),
                self.assertRaises(KeyboardInterrupt),
            ):
                monitor.run(Path(folder), dot_email=enabled)
            self.assertEqual(mailer.call_count, enabled)
            self.assertEqual(mailer.return_value.disk.call_count, enabled)
            self.assertEqual(mailer.return_value.close.call_count, enabled)
