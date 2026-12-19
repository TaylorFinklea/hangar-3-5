import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from hangar import __main__ as cli
from hangar import idle, inventory, monitor
from hangar.engine import GIB


class IdleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.snapshot = self.root / idle.SNAPSHOT

    def test_quiet_requires_all_signals_and_fails_closed(self):
        for seconds, load, free, allowed in [
            (599, 0, 60, False),
            (600, 4, 60, True),
            (601, 5, 60, False),
            (601, 1, 9, False),
            (float("inf"), 0, 60, False),
            (float("nan"), 0, 60, False),
            (None, 0, 60, False),
        ]:
            with (
                self.subTest(seconds=seconds, load=load, free=free),
                patch.object(
                    idle.macos,
                    "idle_seconds",
                    return_value=seconds,
                    side_effect=OSError if seconds is None else None,
                ),
                patch.object(os, "getloadavg", return_value=(load, 0, 0)),
                patch.object(os, "cpu_count", return_value=10),
                patch.object(idle.macos, "available", return_value=free * GIB),
            ):
                self.assertIs(idle.quiet(), allowed)

    def test_eligible_scan_separate_from_manual_and_throttled(self):
        (self.root / "cache").mkdir()
        (self.root / "cache" / "a").write_bytes(b"a" * 4096)
        manual = self.root / "inventory.json"
        manual.write_text("{}")
        with (
            patch.object(Path, "home", return_value=self.root),
            patch.object(
                inventory, "CATEGORIES", {"Cache": "cache", "Docker": "Library/Containers/test"}
            ),
            patch.object(idle, "quiet", return_value=True),
        ):
            idle.Scheduler().collect(self.root, self.fail)
            rows = json.loads(self.snapshot.read_text())
            self.assertEqual(rows[0][:2], ["Cache", "measured"])
            self.assertGreater(rows[0][2], 0)
            self.assertEqual(rows[1], ["Docker", "manual only", None])
            self.assertEqual(manual.read_text(), "{}")
            with patch.object(inventory, "scan") as scan:
                idle.Scheduler().collect(self.root, self.fail)
                scan.assert_not_called()
                os.utime(self.snapshot, (1, 1))
                with inventory.scan_lock(self.root):
                    idle.Scheduler().collect(self.root, self.fail)
                scan.assert_not_called()
            with redirect_stdout(io.StringIO()) as output:
                cli.show_inventory(self.root)
            self.assertIn("Cache", output.getvalue())

    def test_never_walk_when_busy(self):
        with (
            patch.object(idle, "quiet", return_value=False),
            patch.object(inventory, "scan") as scan,
        ):
            idle.Scheduler().collect(self.root, self.fail)
            scan.assert_not_called()
            self.assertFalse(self.snapshot.exists())

    def test_returning_user_preserves_baseline(self):
        self.snapshot.write_text("[]")
        os.utime(self.snapshot, (1, 1))
        with (
            patch.object(Path, "home", return_value=self.root),
            patch.object(inventory, "CATEGORIES", {"A": "missing", "B": "missing2"}),
            patch.object(idle, "quiet", side_effect=[True, True, False]),
        ):
            idle.Scheduler().collect(self.root, self.fail)
        self.assertEqual(self.snapshot.read_text(), "[]")
        self.assertTrue(idle.due(self.snapshot))

    def test_in_progress_walk_is_stopped_and_reaped(self):
        with subprocess.Popen(["/bin/sleep", "20"], stdout=subprocess.PIPE) as child:
            try:
                with (
                    patch.object(subprocess, "Popen", return_value=child),
                    self.assertRaises(inventory.Interrupted),
                ):
                    inventory.measure(self.root, 10, Mock(side_effect=[True, False]))
                self.assertLess(child.returncode, 0)
            finally:
                child.kill()

    def test_slow_walk_does_not_block_samples_or_start_second_walk(self):
        started = threading.Event()
        release = threading.Event()

        def hold(*args, **kwargs):
            started.set()
            release.wait(5)
            return [("Go builds", "measured", 10)]

        scheduler = idle.Scheduler()
        with (
            patch.object(idle, "quiet", return_value=True),
            patch.object(inventory, "scan", side_effect=hold) as scan,
        ):
            scheduler.consider(self.root, self.fail)
            try:
                self.assertTrue(started.wait(2))
                scheduler.consider(self.root, self.fail)
                monitor.Monitor(self.root, self.fail).tick(60, 60 * GIB, lambda: None)
                self.assertEqual(monitor.saved(self.root).samples, [[60, 60 * GIB]])
                scan.assert_called_once()
            finally:
                release.set()
                scheduler.worker.join(2)
        self.assertTrue(self.snapshot.is_file())

    def test_interrupted_walk_backs_off(self):
        scheduler = idle.Scheduler()
        with (
            patch.object(idle, "quiet", return_value=True),
            patch.object(inventory, "scan", side_effect=inventory.Interrupted) as walk,
            patch("time.monotonic", return_value=1) as clock,
        ):
            scheduler.collect(self.root, self.fail)
            clock.return_value = 61
            scheduler.collect(self.root, self.fail)
            walk.assert_called_once()
            clock.return_value = 901
            scheduler.collect(self.root, self.fail)
            self.assertEqual(walk.call_count, 2)

    def test_shutdown_interrupts_worker(self):
        scheduler = idle.Scheduler()
        began = threading.Event()

        def walk(guard):
            began.set()
            scheduler.stop.wait(3)
            if not guard():
                raise inventory.Interrupted
            return []

        with (
            patch.object(idle, "quiet", return_value=True),
            patch.object(inventory, "scan", side_effect=walk),
        ):
            scheduler.consider(self.root, self.fail)
            self.assertTrue(began.wait(2))
            scheduler.close()
            self.assertFalse(scheduler.worker.is_alive())
            self.assertFalse(self.snapshot.exists())

    def test_manual_scan_when_full_or_locked(self):
        with (
            patch.object(os, "nice"),
            inventory.scan_lock(self.root),
            self.assertRaisesRegex(ValueError, "already running"),
        ):
            cli.scan(self.root, False)
        with (
            patch.object(os, "nice"),
            patch.object(Path, "mkdir", side_effect=OSError(28, "full")),
            patch.object(inventory, "scan", return_value=[("Cache", "measured", 42)]),
            redirect_stdout(io.StringIO()) as out,
        ):
            cli.scan(self.root, True)
        self.assertEqual(json.loads(out.getvalue())[0]["allocated_bytes"], 42)
        self.assertFalse((self.root / "inventory.json").exists())

    def test_full_at_baseline_save_preserves_output_and_old_file(self):
        baseline = self.root / "inventory.json"
        baseline.write_text('{"Cache":32}')
        with (
            patch.object(os, "nice"),
            patch.object(inventory, "scan", return_value=[("Cache", "measured", 42)]),
            patch.object(os, "replace", side_effect=OSError(28, "full")),
            redirect_stdout(io.StringIO()) as out,
        ):
            cli.scan(self.root, True)
        self.assertEqual(json.loads(out.getvalue())[0]["change_bytes"], 10)
        self.assertEqual(json.loads(baseline.read_text()), {"Cache": 32})
        self.assertEqual(
            {f.name for f in self.root.iterdir()}, {"inventory.lock", "inventory.json"}
        )
