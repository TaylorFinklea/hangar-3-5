import io
import json
import os
import plistlib
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from hangar import __main__ as cli
from hangar import inventory, macos, monitor
from hangar.engine import GIB, State


class Scenarios(unittest.TestCase):
    def test_growth_observed_not_extrapolated(self):
        s = State()
        self.assertIsNone(s.observe(0, 80 * GIB))
        self.assertIsNone(s.observe(60, 77 * GIB))
        for minute in range(2, 60):
            self.assertIsNone(s.observe(minute * 60, 64 * GIB))
        self.assertEqual(s.observe(3600, 64 * GIB), "warning")
        self.assertIsNone(s.observe(3660, 60 * GIB))

    def test_sleep_and_clock_reversal(self):
        for gap in (8 * 3600, -120):
            s = State()
            s.observe(0, 60 * GIB)
            for m in range(1, 16):
                self.assertIsNone(s.observe(m * 60, 31 * GIB))
            self.assertIsNone(s.observe(900 + gap, 25 * GIB))
            self.assertEqual(s.observe(960 + gap, 5 * GIB), "critical")

    def test_boundary_and_flapping(self):
        s = State()
        for i in range(20):
            self.assertIsNone(s.observe(i * 60, 35 * GIB))
        self.assertEqual(s.observe(1200, 9 * GIB), "critical")
        for i in range(21, 35):
            self.assertIsNone(s.observe(i * 60, (39 + i % 2) * GIB))
        self.assertIsNone(s.observe(36000, 50 * GIB))
        self.assertEqual(s.peak, 3)


class Local(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.notices = []
        self.agent = monitor.Monitor(self.root, self.notices.append)

    def tick(self, minute, free):
        return self.agent.tick(minute * 60, free * GIB, lambda: 100 * GIB)

    def test_offline_lifecycle_including_restart(self):
        with patch("socket.socket", side_effect=AssertionError("network")):
            for minute, free in enumerate([34] * 16 + [19] * 6 + [8] * 3 + [40] * 6):
                if minute in (12, 23):
                    self.agent = monitor.Monitor(self.root, self.notices.append)
                self.tick(minute, free)
        levels = ["warning", "high", "critical", "resolved"]
        self.assertEqual([m.split()[0].lower() for m in self.notices], levels)
        with closing(monitor.connect(self.root, readonly=True)) as db:
            self.assertEqual(
                db.execute("SELECT ts,level FROM events ORDER BY rowid").fetchall(),
                list(zip([900, 1260, 1320, 1800], levels, strict=True)),
            )
        self.assertEqual(monitor.Monitor(self.root).state.peak, 0)
        out = io.StringIO()
        with redirect_stdout(out):
            cli.records(self.root, True)
        for level in levels:
            self.assertIn(level, out.getvalue())

    def test_real_sqlite_full_and_recovery(self):
        # Enforce SQLITE_FULL on a disposable DB without filling the host.
        original = monitor.connect

        def limited(root):
            self.assertEqual(len(self.notices), 1)
            db = original(root)
            db.execute("PRAGMA max_page_count=1")
            return db

        with patch.object(monitor, "connect", limited):
            for i in range(5):
                self.tick(i, 4)
                self.assertTrue(self.agent.degraded)
        self.tick(5, 4)
        self.assertFalse(self.agent.degraded)
        self.assertEqual(len(self.notices), 1)
        with closing(original(self.root, readonly=True)) as db:
            self.assertEqual(db.execute("SELECT level FROM events").fetchall(), [("critical",)])

    def test_retention(self):
        with patch.object(monitor, "HISTORY", 3):
            for i in range(9):
                self.tick(i, 70)
        with closing(monitor.connect(self.root, readonly=True)) as db:
            self.assertEqual(
                db.execute("SELECT count(*),min(ts) FROM samples").fetchone(), (3, 360)
            )

    def test_unwritable_history(self):
        with patch.object(monitor, "connect", side_effect=sqlite3.OperationalError("read only")):
            for i in range(5):
                self.tick(i, 8)
        self.assertEqual(len(self.notices), 1)

    def test_inventory_and_delta(self):
        target = self.root / "cache"
        target.mkdir()
        link = self.root / "link"
        link.symlink_to(target)
        categories = {"A": "cache", "B": "missing", "C": "link"}
        with patch.object(inventory, "CATEGORIES", categories):
            rows = list(inventory.scan(self.root))
            self.assertEqual([r[1] for r in rows], ["measured", "missing", "skipped"])
            self.assertEqual(next(inventory.scan(self.root, budget=0))[1], "budget exhausted")
            with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("du", 10)):
                self.assertEqual(next(inventory.scan(self.root))[1], "timeout")
            with patch("subprocess.run", side_effect=PermissionError):
                self.assertEqual(next(inventory.scan(self.root))[1], "incomplete")
        with (
            patch.object(os, "nice"),
            patch.object(
                inventory, "scan", side_effect=[rows, [("A", "measured", rows[0][2] + 512)]]
            ),
        ):
            out = io.StringIO()
            with redirect_stdout(io.StringIO()):
                cli.scan(self.root, True)
            with redirect_stdout(out):
                cli.scan(self.root, True)
            self.assertEqual(json.loads(out.getvalue())[0]["change_bytes"], 512)
            self.assertNotIn(str(self.root), out.getvalue())

    def test_agent_and_notification_failure(self):
        spec = plistlib.loads(cli.plist())
        self.assertTrue(spec["KeepAlive"])
        self.assertEqual(spec["ProgramArguments"][1:], ["-I", "-m", "hangar", "watch"])
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("osascript", 5)):
            self.assertFalse(macos.notify("test"))

    def test_full_before_first_launch(self):
        with (
            patch("os.umask"),
            patch.object(Path, "mkdir", side_effect=OSError(28, "full")),
            patch.object(macos, "available", return_value=GIB),
            patch("subprocess.run") as notify,
            patch("time.sleep", side_effect=[None, None, KeyboardInterrupt]),
            self.assertRaises(KeyboardInterrupt),
        ):
            monitor.run(self.root / "absent")
        notify.assert_called_once()

    def test_retry_survives_restart(self):
        self.agent.notify = lambda message: False
        self.tick(0, 8)
        self.agent = monitor.Monitor(self.root, self.notices.append)
        self.tick(1, 8)
        self.tick(2, 8)
        self.assertEqual(len(self.notices), 1)
        with closing(monitor.connect(self.root, readonly=True)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 1)

    def test_partial_and_malformed_state(self):
        self.tick(0, 60)
        with closing(monitor.connect(self.root)) as db:
            for statement in [
                "UPDATE current SET body='{\"samples\":null}'",
                "DELETE FROM current",
            ]:
                db.execute(statement)
                db.commit()
                with (
                    patch.object(macos, "available", return_value=60 * GIB),
                    redirect_stdout(io.StringIO()) as output,
                ):
                    cli.status(self.root)
                self.assertIn("unavailable", output.getvalue())
                self.assertEqual(monitor.Monitor(self.root).state.samples, [])

    def test_corrupt_baseline(self):
        path = self.root / "inventory.json"
        path.write_text("[]")
        with (
            patch.object(os, "nice"),
            patch.object(inventory, "scan", return_value=[("A", "measured", 42)]),
            redirect_stdout(io.StringIO()),
        ):
            cli.scan(self.root, True)
        self.assertEqual(json.loads(path.read_text()), {"A": 42})
