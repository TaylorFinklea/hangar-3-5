import io
import json
import plistlib
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from hangar import __main__ as cli
from hangar import health, monitor
from hangar.engine import GIB


class MacHealth(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_cpu_interval(self):
        a = (100, 50, (10, 20, 30, 40))
        b = (160, 110, (20, 30, 100, 50))
        self.assertEqual(health.utilization(a, b), 30)
        for bad in (
            None,
            (160, 109, a[2]),
            (160, 80, b[2]),
            (99, 110, b[2]),
            (260, 210, b[2]),
            (160, 110, (9, 30, 100, 50)),
        ):
            self.assertIsNone(health.utilization(a, bad))
        self.assertIsNone(health.utilization(None, a))

    def test_pressure(self):
        for code, label in (("1", "normal"), ("2", "warning"), ("4", "critical"), ("3", None)):
            with patch.object(health, "output", return_value=code + "\n"):
                self.assertEqual(health.pressure(), label)

    def test_battery_allowlist(self):
        def read(maximum, cycles, condition):
            item = {
                "sppower_battery_health_info": {
                    "sppower_battery_health_maximum_capacity": maximum,
                    "sppower_battery_cycle_count": cycles,
                    "sppower_battery_health": condition,
                    "serial": "PRIVATE",
                },
                "sppower_battery_charge_info": {"sppower_battery_state_of_charge": 32},
            }
            with patch.object(
                health, "output", return_value=json.dumps({"SPPowerDataType": [item]})
            ):
                return health.battery()

        self.assertEqual(read("93%", 0, "Good"), ("present", 93, 0, "Good"))
        self.assertEqual(read("101%", True, "PRIVATE"), ("present", None, None, None))
        for batteries, status in (("", "absent"), (plistlib.dumps([{}]).decode(), "unknown")):
            with patch.object(
                health,
                "output",
                side_effect=['{"SPPowerDataType":[]}', batteries],
            ):
                self.assertEqual(health.battery()[0], status)

    def test_partial_and_hourly(self):
        s = health.Sampler()
        with (
            patch.object(health, "ticks", side_effect=OSError),
            patch.object(health, "pressure", return_value="normal"),
            patch.object(
                health, "battery", side_effect=subprocess.TimeoutExpired("power", 5)
            ) as power,
            patch("time.time", side_effect=[100, 160, 3700]),
        ):
            for _ in range(3):
                s.collect(self.root, self.fail)
        self.assertEqual(power.call_count, 2)
        rows, power_rows = health.history(self.root, 3700)
        self.assertEqual(rows[0], (3700, None, "normal"))
        self.assertEqual(len(power_rows), 2)
        self.assertEqual(power_rows[0][1], "unknown")

    def test_restart_keeps_hourly_spacing_and_unknown_readings(self):
        health.save(self.root, 100, None, None, ("present", 95, 0, "Good"))
        with (
            patch.object(health, "ticks", return_value=None),
            patch.object(health, "pressure", return_value=None),
            patch.object(health, "battery") as battery,
            patch("time.time", return_value=160),
            redirect_stdout(io.StringIO()) as out,
        ):
            health.Sampler().collect(self.root, self.fail)
            cli.mac_health(self.root, latest=True)
        battery.assert_not_called()
        self.assertIn("95% maximum capacity · 0 cycles", out.getvalue())
        self.assertIn("CPU unknown · memory pressure unknown", out.getvalue())

    def test_retention_and_clock_rollback(self):
        now = health.WEEK + 100
        health.save(self.root, 1, None, None, ("absent", None, None, None))
        with closing(sqlite3.connect(self.root / health.DB)) as db, db:
            db.executemany(
                "INSERT INTO readings(ts) VALUES (?)", ((now - i,) for i in range(10082))
            )
            db.executemany("INSERT INTO battery(ts) VALUES (?)", ((now - i,) for i in range(170)))
        health.save(self.root, now - 1, 2, "normal", None)
        rows, batteries = health.history(self.root, now)
        self.assertEqual((len(rows), len(batteries)), (10080, 168))
        self.assertEqual(rows[0][0], now - 1)
        self.assertEqual(health.history(self.root, now + health.WEEK), ([], []))
        health.save(self.root, now + health.WEEK, 1, None, None)
        with closing(sqlite3.connect(self.root / health.DB)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM readings").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM battery").fetchone()[0], 0)

    def test_old_disk_database_and_broken_health_file(self):
        disk = monitor.Monitor(self.root, lambda _: True)
        disk.tick(60, 50 * GIB, lambda: None)
        self.assertEqual(health.history(self.root, 60), ([], []))
        (self.root / health.DB).write_bytes(b"broken")
        warnings = []
        with (
            patch.object(health, "ticks", return_value=None),
            patch.object(health, "output", side_effect=OSError),
        ):
            health.Sampler().collect(self.root, warnings.append)
        self.assertEqual(len(warnings), 1)
        disk.tick(120, 8 * GIB, lambda: None)
        self.assertTrue(monitor.saved(self.root).peak)
        with (
            redirect_stdout(io.StringIO()) as out,
            patch.object(cli.macos, "available", return_value=50 * GIB),
            patch.object(cli.macos, "important", return_value=None),
        ):
            cli.status(self.root)
        self.assertIn("Mac health history unavailable", out.getvalue())
        self.assertIn("Last incident state", out.getvalue())

    def test_failed_writes_warn_once_and_preserve_battery_cadence(self):
        sampler = health.Sampler()
        warnings = []
        with (
            patch.object(health, "ticks", return_value=None),
            patch.object(health, "pressure", return_value=None),
            patch.object(health, "battery", return_value=("absent", None, None, None)) as power,
            patch("time.time", side_effect=[100, 160, 220, 280]),
            patch.object(health, "save", side_effect=[OSError, OSError, None, OSError]),
        ):
            for _ in range(4):
                sampler.collect(self.root, warnings.append)
        self.assertEqual(power.call_count, 1)
        self.assertEqual(len(warnings), 2)

    def test_busy_sensor_does_not_delay_disk_loop(self):
        started, release = threading.Event(), threading.Event()

        def slow(*args):
            started.set()
            release.wait(5)

        def wait(_):
            self.assertTrue(started.wait(1))
            if len(samples) == 2:
                raise KeyboardInterrupt

        samples = []

        def space():
            samples.append(True)
            return 50 * GIB

        sampler = health.Sampler()
        try:
            with (
                patch("os.umask"),
                patch.object(health, "Sampler", return_value=sampler),
                patch.object(sampler, "collect", side_effect=slow) as collect,
                patch.object(monitor.macos, "available", side_effect=space),
                patch.object(monitor.idle.Scheduler, "consider"),
                patch("time.sleep", side_effect=wait),
                self.assertRaises(KeyboardInterrupt),
            ):
                monitor.run(self.root)
            self.assertEqual(collect.call_count, 1)
            with closing(monitor.connect(self.root, readonly=True)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM samples").fetchone()[0], 2)
        finally:
            release.set()
            sampler.worker.join(2)
