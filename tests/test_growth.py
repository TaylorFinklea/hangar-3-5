import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from evals import growth
from hangar import __main__ as cli
from hangar import evidence, history, inventory, investigations, luna, macos, phone
from hangar.engine import GIB, State


class Growth(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / history.SNAPSHOT
        self.side = self.root / history.HISTORY
        self.now = int(time.time())
        self.state = State()
        self.state.observe(self.now, 5 * GIB)
        self.rows = [
            ["Go builds", "measured", 5 * GIB],
            ["Xcode builds", "measured", 12 * GIB],
            ["Simulator devices", "timeout", None],
            ["npm", "measured", 0],
        ]

    def save(self, rows, age=0, free=5):
        # Control the completion timestamp without modifying the real scheduler.
        write = inventory.write_json

        def timed(path, value):
            write(path, value)
            if path == self.path:
                os.utime(path, (self.now - age, self.now - age))

        with patch.object(inventory, "write_json", side_effect=timed):
            history.save(self.root, rows, free * GIB)

    def packet(self):
        return evidence.build(self.root, self.state)

    def test_consecutive_only(self):
        self.save(
            [
                ["Go builds", "measured", GIB],
                ["Xcode builds", "measured", 13 * GIB],
                ["Simulator devices", "measured", 8 * GIB],
                ["npm", "measured", 0],
            ],
            21600,
            30,
        )
        self.save(self.rows)
        packet = self.packet()
        self.assertEqual(packet["change_mib"], {"go": 4096, "xcode": -1024, "npm": 0})
        self.assertEqual(packet["idle_free_change_mib"], -25 * 1024)
        self.assertEqual(packet["gap_seconds"], 21600)
        self.assertIn("simulators", packet["unknown"])
        with redirect_stdout(io.StringIO()) as text:
            cli.show_inventory(self.root)
        self.assertIn("+4,096.0 MiB", text.getvalue())
        self.assertIn("unknown", text.getvalue())
        self.save([["Simulator devices", "measured", 9 * GIB]], -1)
        self.state.samples[-1] = (self.now + 1, 5 * GIB)
        self.assertEqual(self.packet()["change_mib"], {})
        self.assertEqual(set(json.loads(self.side.read_text())), {"format", "latest", "previous"})
        self.assertNotIn("previous", json.loads(self.side.read_text())["previous"])

    def test_unusable_history(self):
        for prior, latest in ((90000, 0), (0, 1), (21600, -1), (70000, 50000)):
            self.save(self.rows, prior)
            self.save(self.rows, latest)
            self.assertNotIn("change_mib", self.packet())
        self.save(self.rows, 21600)
        self.save(self.rows)
        data = json.loads(self.side.read_text())
        data["format"] = "other"
        self.side.write_text(json.dumps(data))
        self.assertNotIn("change_mib", self.packet())
        self.side.unlink()
        self.side.symlink_to(self.path)
        self.assertNotIn("change_mib", self.packet())

    def test_legacy_first_and_failed_write(self):
        inventory.write_json(self.path, [["Go builds", "measured", GIB]])
        os.utime(self.path, (self.now - 21600, self.now - 21600))
        self.save(self.rows, 60)
        self.assertEqual(self.packet()["change_mib"], {"go": 4096})
        self.assertNotIn("idle_free_change_mib", self.packet())
        real = inventory.write_json

        def fail(path, rows):
            if path == self.side:
                raise OSError("full")
            real(path, rows)

        with patch.object(inventory, "write_json", side_effect=fail), self.assertRaises(OSError):
            history.save(self.root, [["Go builds", "measured", 8 * GIB]], 4 * GIB)
        self.assertNotIn("change_mib", self.packet())
        self.assertEqual(len(history.read(self.path)[1][0]), 3)

    def test_phone_and_saved_explanation(self):
        self.save([["Go builds", "measured", GIB]], 21600)
        self.save(self.rows)
        worker = investigations.Investigator(self.root, self.fail, lambda msg: True, ntfy=True)
        self.addCleanup(worker.close)
        with (
            patch.object(macos, "available", return_value=5 * GIB),
            patch.object(luna, "investigate", return_value=["pause_writes", "review_go"]),
            patch.object(phone, "publish", return_value=True) as send,
        ):
            worker.handle(self.state, "opening")
        message = send.call_args.args[0]
        self.assertIn("Go builds grew 4,096 MiB over 6.0 h", message)
        self.assertIn("Pause optional", message)
        self.assertIn("Inspect Go builds", message)
        small = dict(self.packet(), change_mib={"go": 255})
        self.assertEqual(evidence.growth_note(small, ["review_go"]), "")
        self.assertEqual(evidence.growth_note(self.packet(), ["review_xcode"]), "")
        self.side.unlink()
        with redirect_stdout(io.StringIO()) as text:
            cli.explain(self.root)
        self.assertIn("+4,096 MiB", text.getvalue())
        self.assertIn("cannot establish", text.getvalue())

    def test_payload_cap_and_trials(self):
        rows = [[k, "measured", 2**63 - 1] for k in evidence.KINDS]
        self.save([[k, "measured", 0] for k in evidence.KINDS], 21600)
        self.save(rows)
        self.assertLess(len(evidence.request(self.packet())[0].encode()), 4096)
        without, with_history = growth.fixture("regrowth")
        self.assertEqual(growth.rules(without)[1], "review_xcode")
        self.assertEqual(growth.rules(with_history)[1], "review_go")
        with (
            patch.object(growth, "qualify"),
            patch.object(luna, "investigate", side_effect=lambda p, _: growth.rules(p)) as ask,
            patch.object(phone, "publish") as send,
            redirect_stdout(io.StringIO()),
        ):
            growth.run(True)
            self.assertEqual(ask.call_count, 4)
            send.assert_not_called()

    def test_slow_devices_never_summed(self):
        sims = self.root / inventory.CATEGORIES["Simulator devices"]
        sims.mkdir(parents=True)
        for i in range(150):
            (sims / f"00000000-0000-0000-0000-{i:012d}").mkdir()
        (self.root / inventory.CATEGORIES["Go builds"]).mkdir(parents=True)
        (sims / "ffffffff-ffff-ffff-ffff-ffffffffffff").touch()
        (sims / "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa").symlink_to(self.root)
        calls = []

        def probe(path, timeout, guard):
            calls.append(Path(path))
            if len(calls) in (2, 3):
                raise subprocess.TimeoutExpired("du", timeout)
            return Mock(returncode=0, stdout=b"4096")

        with patch.object(inventory, "measure", side_effect=probe):
            rows = list(inventory.scan(self.root, guard=lambda: True))
        self.assertEqual(calls[0], self.root / inventory.CATEGORIES["Go builds"])
        self.assertEqual(calls[1], sims)
        self.assertEqual(len(calls), 130)
        self.assertIsNone(rows[-1][2])
        self.assertIn("127/150", rows[-1][1])
        self.assertNotIn("00000000", json.dumps(rows))
        with (
            patch.object(inventory, "measure", side_effect=subprocess.TimeoutExpired("du", 1)),
            self.assertRaises(inventory.Interrupted),
        ):
            inventory.simulators(sims, time.monotonic() + 60, Mock(side_effect=[True, False]))

    def test_fallback_respects_deadline(self):
        sims = self.root / "devices"
        sims.mkdir()
        for i in range(5):
            (sims / f"00000000-0000-0000-0000-{i:012d}").mkdir()
        elapsed = 0
        limits = []

        def timeout(path, limit, guard):
            nonlocal elapsed
            limits.append(limit)
            elapsed += limit
            raise subprocess.TimeoutExpired("du", limit)

        with (
            patch.object(inventory, "measure", side_effect=timeout),
            patch.object(time, "monotonic", side_effect=lambda: elapsed),
        ):
            status, value = inventory.simulators(sims, 5, lambda: True)
        self.assertEqual(limits, [3.5, 1, 0.5])
        self.assertIn("partial", status)
        self.assertIsNone(value)

    def test_inaccessible_device_preserves_other_probes(self):
        sims = self.root / "devices"
        sims.mkdir()
        for i in range(2):
            (sims / f"00000000-0000-0000-0000-{i:012d}").mkdir()
        with patch.object(
            inventory, "allocation", side_effect=[("incomplete", None), ("measured", 123)]
        ) as probe:

            def check(path):
                if path.name.endswith("0"):
                    raise PermissionError
                return path

            with patch.object(Path, "resolve", autospec=True, side_effect=check):
                status, value = inventory.simulators(sims, time.monotonic() + 60, None)
        self.assertEqual(probe.call_count, 2)
        self.assertIn("1 measured, coverage and total unknown", status)
        self.assertIsNone(value)

    def test_phone_includes_inspection_after_coverage_step(self):
        self.save([["Go builds", "measured", GIB]], 21600, 36)
        self.save(self.rows, 0, 32)
        warning = State()
        for i in range(16):
            warning.observe(self.now - (15 - i) * 60, 32 * GIB)
        worker = investigations.Investigator(self.root, self.fail, lambda msg: True, ntfy=True)
        self.addCleanup(worker.close)
        with (
            patch.object(macos, "available", return_value=32 * GIB),
            patch.object(luna, "investigate", return_value=["check_coverage", "review_go"]),
            patch.object(phone, "publish", return_value=True) as send,
        ):
            worker.handle(warning, "opening")
        message = send.call_args.args[0]
        self.assertIn("Review missing", message)
        self.assertIn("Inspect Go builds", message)
        self.assertIn("Go builds grew", message)
