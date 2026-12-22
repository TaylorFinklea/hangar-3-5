import io
import json
import os
import plistlib
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from hangar import __main__ as cli
from hangar import evidence, idle, investigations, luna, monitor
from hangar.engine import GIB, State


class Investigations(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.file = self.root / idle.SNAPSHOT
        self.now = int(time.time())
        self.state = State()
        self.state.observe(self.now, 5 * GIB)
        self.messages = []
        self.worker = investigations.Investigator(
            self.root, self.messages.append, self.messages.append
        )
        self.addCleanup(self.worker.close)
        self.agent = monitor.Monitor(self.root, self.messages.append, self.worker)
        self.enterContext(patch.object(monitor.macos, "available", return_value=40 * GIB))

    def test_safe_vocabulary(self):
        self.file.write_text(
            json.dumps([["Go builds", "measured", 3 * GIB], ["Simulator devices", "timeout", None]])
        )
        packet = evidence.build(self.root, self.state)
        self.assertEqual(packet["allocated_mib"], {"go": 3072})
        self.assertIn("simulators", packet["unknown"])
        choices = evidence.options(packet)
        for bad in (
            {"ranked": ["review_go"]},
            {"ranked": ["pause_writes", "review_simulators"]},
            {"ranked": ["pause_writes"], "command": "CANARY"},
            {"ranked": ["pause_writes", "pause_writes"]},
            {"ranked": ["pause_writes", "CANARY"]},
        ):
            with self.assertRaises(ValueError):
                evidence.validate(bad, choices)
        os.utime(self.file, (1, 1))
        self.assertFalse(evidence.build(self.root, self.state)["allocated_mib"])
        for contents in (
            '[["/Users/CANARY","measured",1024]]',
            '[["Go builds","CANARY",1]]',
            '[["Go builds","measured","CANARY"]]',
            "CANARY" * 2000,
        ):
            self.file.write_text(contents)
            prompt, _ = evidence.request(evidence.build(self.root, self.state))
            self.assertNotIn("CANARY", prompt)

    def test_transitions_restart_and_daily_limit(self):
        def tick(i, gib):
            self.agent.tick(self.now + i * 60, gib * GIB, lambda: None)
            self.worker.jobs.join()

        with patch.object(luna, "investigate", return_value=["compare_history"]) as ask:
            for i in range(16):
                tick(i, 34)
            self.agent = monitor.Monitor(self.root, self.messages.append, self.worker)
            for i in range(16, 22):
                tick(i, 19)
            ask.assert_called_once()
            ask.return_value = ["pause_writes"]
            tick(22, 8)
            tick(23, 6)
            self.assertEqual(ask.call_count, 2)
            self.worker.handle(self.agent.state, "critical")
            for i in range(24, 30):
                tick(i, 50)
            tick(30, 6)
            self.assertEqual(ask.call_count, 3)
            self.assertFalse(investigations.claim(self.root, 321, "opening", self.now + 3600))
            self.assertTrue(investigations.claim(self.root, 321, "opening", self.now + 86400 + 901))

    def test_skip_when_unsafe(self):
        with patch.object(luna, "investigate") as ask:
            self.agent.tick(self.now, 100, lambda: None)
            self.worker.jobs.join()
            self.agent.state = State()
            with patch.object(self.agent, "save", side_effect=sqlite3.OperationalError):
                self.agent.tick(self.now + 60, 3 * GIB, lambda: None)
            self.worker.jobs.join()
            ask.assert_not_called()
            self.assertIsNone(investigations.latest(self.root))

    def test_sampling_while_offline_then_shutdown(self):
        entered = threading.Event()

        def stuck(packet, stop):
            entered.set()
            stop.wait(4)
            raise luna.Unavailable("offline")

        with patch.object(luna, "investigate", side_effect=stuck) as ask:
            self.agent.tick(self.now, 5 * GIB, lambda: None)
            self.assertTrue(entered.wait(2))
            self.agent.tick(self.now + 60, 4 * GIB, lambda: None)
            self.assertEqual(monitor.saved(self.root).samples[-1][1], 4 * GIB)
            self.worker.close()
            self.assertFalse(self.worker.worker.is_alive())
            self.assertEqual(investigations.latest(self.root)[1], "unavailable")
            ask.assert_called_once()

    def test_opt_in_and_billing(self):
        self.assertNotIn("--luna", plistlib.loads(cli.plist())["ProgramArguments"])
        self.assertIn("--luna", plistlib.loads(cli.plist(luna=True))["ProgramArguments"])
        flags = {
            "ordinaryUsageAllowed": True,
            "rateLimits": {
                "limitId": "codex",
                "spendControlReached": False,
                "credits": {"hasCredits": False, "unlimited": False},
            },
        }
        self.assertTrue(luna.included(flags))
        self.assertFalse(luna.included({}))
        flags["rateLimits"]["credits"]["hasCredits"] = True
        self.assertFalse(luna.included(flags))
        flags["ordinaryUsageAllowed"] = False
        flags["rateLimits"]["credits"]["hasCredits"] = False
        self.assertFalse(luna.included(flags))

    def test_agent_memory_import_stays_disabled(self):
        # Codex 0.179.0 enables this by default.
        args = luna.command("codex", "schema")
        self.assertEqual(args[args.index("external_agent_memory_import") - 1], "--disable")

    def test_missing_cli_pipe_fails_closed_and_reaps_child(self):
        for missing in ("stdin", "stdout"):
            with (
                self.subTest(missing=missing),
                patch("subprocess.Popen") as spawn,
                patch("os.killpg") as kill,
            ):
                child = spawn.return_value.__enter__.return_value
                setattr(child, missing, None)
                with self.assertRaisesRegex(luna.Unavailable, "cli_failed"):
                    luna.run(["unused"], self.root, threading.Event())
                kill.assert_called_once()
                child.wait.assert_called_once()

    def test_timeout_and_output_cap(self):
        with self.assertRaisesRegex(luna.Unavailable, "timeout"):
            luna.run(["/bin/sleep", "10"], self.root, threading.Event(), timeout=0.05)
        with self.assertRaisesRegex(luna.Unavailable, "output_limit"):
            luna.run(["/usr/bin/yes"], self.root, threading.Event())

    def test_tool_event_rejected(self):
        with self.assertRaises(luna.Unavailable):
            luna.result(b'{"type":"item.completed","item":{"type":"command_execution"}}', {})

    def test_local_rendering(self):
        with patch.object(luna, "investigate", return_value=["pause_writes"]):
            self.worker.handle(self.state, "opening")
        with redirect_stdout(io.StringIO()) as out:
            cli.explain(self.root)
        self.assertIn("Pause optional", out.getvalue())
        self.assertIn("cannot establish", out.getvalue())

    def test_unsafe_snapshot(self):
        other = self.root / "other"
        other.write_text(json.dumps([["Go builds", "measured", 2 * GIB]]))
        self.file.symlink_to(other)
        self.assertEqual(evidence.measurements(self.root, self.now), (None, {}, {}))
        self.file.unlink()
        os.mkfifo(self.file)
        self.assertEqual(evidence.measurements(self.root, self.now), (None, {}, {}))

    def test_corrupt_restart_waits_for_recovery(self):
        with patch.object(luna, "investigate", return_value=["pause_writes"]) as ask:
            self.agent.tick(self.now, 5 * GIB, lambda: None)
            self.worker.jobs.join()
            with monitor.connect(self.root) as db:
                body = json.loads(db.execute("SELECT body FROM current").fetchone()[0])
                body["samples"].insert(0, [self.now - 200, 50 * GIB])
                db.execute("UPDATE current SET body=?", (json.dumps(body),))
            db.close()
            for i in (1, 2):
                self.agent = monitor.Monitor(self.root, self.messages.append, self.worker)
                self.agent.tick(self.now + i * 60, 4 * GIB, lambda: None)
                self.worker.jobs.join()
                self.assertTrue(self.agent.state.investigation_hold)
                ask.assert_called_once()
            for i in range(3, 9):
                self.agent.tick(self.now + i * 60, 50 * GIB, lambda: None)
            self.agent.tick(self.now + 540, 4 * GIB, lambda: None)
            self.worker.jobs.join()
            self.assertEqual(ask.call_count, 2)

    def test_rapid_fraction(self):
        state = State()
        for i in range(60):
            state.observe(self.now - 3600 + i * 60, 80 * GIB)
        state.observe(self.now, 65 * GIB - 1)
        self.assertIn("pause_writes", evidence.options(evidence.build(self.root, state)))

    def test_previous_ready(self):
        with patch.object(luna, "investigate", return_value=["pause_writes"]):
            self.worker.handle(self.state, "opening")
        investigations.claim(self.root, self.now, "critical", self.now + 60)
        with redirect_stdout(io.StringIO()) as out:
            cli.explain(self.root)
        self.assertIn("Previous result", out.getvalue())
        self.assertIn("Pause optional", out.getvalue())

    def test_partial_and_inconsistent_restart(self):
        with patch.object(luna, "investigate") as ask:
            self.agent.tick(self.now, 50 * GIB, lambda: None)
            with monitor.connect(self.root) as db:
                body = json.loads(db.execute("SELECT body FROM current").fetchone()[0])
            db.close()
            for invalid in (
                {"samples": [[self.now, 5 * GIB]]},
                dict(body, warning_since=self.now),
                dict(
                    body, samples=[[self.now, 5 * GIB]], warning_since=self.now, high_since=self.now
                ),
            ):
                with monitor.connect(self.root) as db:
                    db.execute("UPDATE current SET body=?", (json.dumps(invalid),))
                db.close()
                agent = monitor.Monitor(self.root, self.messages.append, self.worker)
                agent.tick(self.now + 60, 5 * GIB, lambda: None)
                self.worker.jobs.join()
                self.assertTrue(agent.state.investigation_hold)
                ask.assert_not_called()

    def test_clock_rollback_and_legacy_restart(self):
        agent = monitor.Monitor(self.root, self.messages.append)
        for t in (self.now, self.now - 60):
            agent.tick(t, 5 * GIB, lambda: None)
        with monitor.connect(self.root) as db:
            body = json.loads(db.execute("SELECT body FROM current").fetchone()[0])
            del body["investigation_hold"]
            db.execute("UPDATE current SET body=?", (json.dumps(body),))
        db.close()
        restored = monitor.Monitor(self.root, self.messages.append)
        self.assertEqual(restored.state.opened, self.now)
        self.assertFalse(restored.state.investigation_hold)
        self.assertIsNone(restored.tick(self.now - 30, 4 * GIB, lambda: None))

    def test_timer_before_untrimmed_window_and_inverted_timers(self):
        agent = monitor.Monitor(self.root, self.messages.append)
        agent.tick(self.now, 19 * GIB, lambda: None)
        with monitor.connect(self.root) as db:
            body = json.loads(db.execute("SELECT body FROM current").fetchone()[0])
        db.close()
        with self.assertRaises(ValueError):
            State.restore(dict(body, warning_since=self.now - 240, high_since=self.now - 240))
        with self.assertRaises(ValueError):
            State.restore(dict(body, high_since=self.now - 240))
        for i in range(1, 65):
            agent.state.observe(self.now + i * 60, 19 * GIB)
        body = json.loads(json.dumps(vars(agent.state)))
        State.restore(body)
        with self.assertRaises(ValueError):
            State.restore(dict(body, warning_since=self.now + 60))
