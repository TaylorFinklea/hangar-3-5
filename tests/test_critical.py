import io
import json
import os
import plistlib
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from hangar import __main__ as cli
from hangar import deck, evidence, history, inventory, investigations, luna, macos, monitor
from hangar.engine import GIB, State


class Critical(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.now = int(time.time())
        self.state = State()
        self.state.observe(self.now, 6 * GIB)
        self.messages = []
        self.worker = investigations.Investigator(
            self.root, self.messages.append, self.messages.append, reports=True, critical_scan=True
        )
        self.addCleanup(self.worker.close)
        self.free = self.enterContext(patch.object(macos, "available", return_value=5 * GIB))
        self.scan = self.enterContext(
            patch.object(
                inventory,
                "scan",
                return_value=[
                    ("Go builds", "measured", 4 * GIB),
                    ("Simulator devices", "timeout", None),
                ],
            )
        )
        self.ask = self.enterContext(
            patch.object(luna, "investigate", return_value=["pause_writes", "review_go"])
        )
        self.publish = self.enterContext(patch.object(deck, "publish"))
        self.saved = self.root / history.SNAPSHOT
        self.saved.write_text(json.dumps([["Go builds", "measured", 9 * GIB]]))
        os.utime(self.saved, (self.now - 3600, self.now - 3600))

    def test_active_critical_and_no_duplicate(self):
        original = self.saved.read_bytes()
        with patch.object(macos, "idle_seconds", return_value=0):
            self.worker.handle(self.state, "opening")
            self.worker.handle(self.state, "opening")
        self.scan.assert_called_once()
        self.assertEqual(self.scan.call_args.kwargs["budget"], 30)
        self.ask.assert_called_once()
        self.publish.assert_called_once()
        packet = self.ask.call_args.args[0]
        self.assertEqual(packet["source"], "diagnostic")
        self.assertEqual(packet["allocated_mib"], {"go": 4096})
        self.assertIn("simulators", packet["unknown"])
        self.assertNotIn("change_mib", packet)
        self.assertEqual(packet["free_mib"], 6144)
        self.assertEqual(self.saved.read_bytes(), original)
        self.assertFalse((self.root / history.HISTORY).exists())
        self.assertFalse((self.root / "inventory.json").exists())
        with redirect_stdout(io.StringIO()) as out:
            cli.explain(self.root)
        self.assertIn("after detection", out.getvalue())
        self.assertIn("independent of idle baselines", out.getvalue())

    def test_escalation_and_busy_fallback(self):
        state = State()
        for i in range(6):
            state.observe(self.now - 360 + i * 60, 17 * GIB)
        self.ask.return_value = ["review_go"]
        self.worker.handle(state, "opening")
        self.scan.assert_not_called()
        state.observe(self.now, 6 * GIB)
        self.ask.return_value = ["pause_writes"]
        with inventory.scan_lock(self.root):
            self.worker.handle(state, "critical")
        self.scan.assert_not_called()
        packet = self.ask.call_args.args[0]
        self.assertEqual(packet["source"], "idle_fallback")
        self.assertIn("60 min", evidence.description(packet))
        self.assertEqual(self.publish.call_count, 2)

    def test_cancel_and_low_space(self):
        self.free.return_value = GIB - 1
        self.worker.handle(self.state, "opening")
        self.scan.assert_not_called()
        self.free.return_value = 2 * GIB

        def lose_space(*, budget, guard):
            self.assertTrue(guard())
            self.free.return_value = GIB - 1
            self.assertFalse(guard())
            raise inventory.Interrupted

        self.scan.side_effect = lose_space
        self.worker.handle(self.state, "opening")
        self.ask.assert_not_called()
        self.publish.assert_not_called()
        self.assertEqual(investigations.latest(self.root)[1], "unavailable")

    def test_shutdown_while_sampling(self):
        began = threading.Event()

        def wait(*, budget, guard):
            began.set()
            self.worker.stop.wait(3)
            if not guard():
                raise inventory.Interrupted
            return []

        self.scan.side_effect = wait
        agent = monitor.Monitor(self.root, self.messages.append, self.worker)
        agent.tick(self.now, 6 * GIB, lambda: None)
        self.assertTrue(began.wait(2))
        agent.tick(self.now + 60, 5 * GIB, lambda: None)
        self.assertEqual(monitor.saved(self.root).samples[-1][1], 5 * GIB)
        self.worker.close()
        self.ask.assert_not_called()
        self.assertFalse(self.worker.worker.is_alive())

    def test_quota_blocks_scan(self):
        for i in range(3):
            investigations.claim(self.root, i, "opening", self.now)
        self.worker.handle(self.state, "opening")
        self.scan.assert_not_called()
        self.ask.assert_not_called()

    def test_unavailable_and_deck_failure(self):
        self.ask.side_effect = luna.Unavailable("CANARY")
        self.scan.return_value = []
        self.publish.side_effect = OSError("CANARY")
        self.worker.handle(self.state, "opening")
        doc = deck.manifest(*self.publish.call_args.args)
        self.assertIn("Luna unavailable", json.dumps(doc))
        self.assertNotIn("CANARY", json.dumps(doc) + str(self.messages))
        self.assertIn("idle_fallback", self.publish.call_args.args[3].values())

    def test_flags(self):
        self.assertNotIn(b"--deck", cli.plist(luna=True))
        args = plistlib.loads(cli.plist(luna=True, critical_scan=True, reports=True))[
            "ProgramArguments"
        ]
        self.assertEqual(args[-2:], ["--critical-scan", "--deck"])


class Deck(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(Path, "home", return_value=self.root))
        state = State()
        state.observe(1000, 6 * GIB)
        self.packet = evidence.build(self.root, state)
        self.args = (1000, "opening", 1000, self.packet, {"ranked": ["pause_writes"]})

    def test_quiet_atomic_publication_and_repeat(self):
        with patch.object(deck, "command") as cmd:
            deck.publish(*self.args)
            run = self.root / ".harness/reports/hangar-3-5/disk-1000-opening"
            report = run / "report.json"
            doc = json.loads(report.read_text())
            self.assertEqual(doc["status"], "done")
            self.assertEqual(doc["created"], "1970-01-01T00:16:40+00:00")
            self.assertNotIn(str(self.root), report.read_text())
            self.assertEqual(cmd.call_args_list[0].args[0], "validate")
            self.assertNotEqual(Path(cmd.call_args_list[0].args[1]).name, "report.json")
            alert = cmd.call_args.args
            self.assertIn("Reports → hangar-3-5", alert[alert.index("--detail") + 1])
            self.assertEqual(alert[alert.index("--severity") + 1], "info")
            self.assertEqual(alert[alert.index("--key") + 1], "disk-1000")
            self.assertIn("/r/hangar-3-5/disk-1000-opening", alert)
            response = run / "responses.json"
            response.write_text("untouched")
            prior = report.stat().st_ino
            deck.publish(*self.args)
            self.assertEqual(cmd.call_count, 3)
            self.assertEqual(response.read_text(), "untouched")
            self.assertEqual(report.stat().st_ino, prior)
            deck.publish(1000, "critical", 1200, self.packet, None)
            self.assertIn("disk-1000", cmd.call_args.args)
            self.assertIn("/r/hangar-3-5/disk-1000-critical", cmd.call_args.args)

    def test_invalid_evidence_and_redirect(self):
        with patch.object(deck, "command") as cmd:
            for change in (
                {"severity": "CANARY"},
                {"allocated_mib": {"CANARY": 1}},
                {"source": "CANARY"},
            ):
                with self.assertRaises(ValueError):
                    deck.publish(1000, "opening", 1000, self.packet | change, None)
            with self.assertRaises(ValueError):
                deck.publish(1000, "opening", 1000, self.packet, {"ranked": ["CANARY"]})
            (self.root / ".harness").symlink_to(self.root)
            with self.assertRaises(ValueError):
                deck.publish(*self.args)
            cmd.assert_not_called()
