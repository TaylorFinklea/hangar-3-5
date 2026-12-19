import json
import plistlib
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from hangar import export, monitor
from hangar.engine import GIB


class Export(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.alert = Mock()
        self.worker = Mock()
        self.watcher = monitor.Monitor(self.root, self.alert, self.worker)
        self.now = 1700000000
        self.watcher.tick(self.now, 50 * GIB, lambda: None)
        self.host = "gateway.example.org"
        self.send = self.enterContext(patch.object(export, "send", return_value="accepted"))
        self.assertEqual(export.once(self.root, self.now, initialize=self.host), "initialized")

    def tick(self, offset=60, free=6):
        self.watcher.tick(self.now + offset, free * GIB, lambda: None)

    def once(self, offset=60):
        return export.once(self.root, self.now + offset)

    def test_dedicated_agent_and_destination(self):
        agent = plistlib.loads(export.plist())
        self.assertEqual(agent["AssociatedBundleIdentifiers"], [export.APP_ID])
        self.assertEqual(agent["Label"], export.LABEL)
        self.assertEqual(agent["StartInterval"], 60)
        self.assertTrue(agent["RunAtLoad"])
        app = Path.home() / "Applications/Hangar 3-5 Export.app/Contents/MacOS/HangarExport"
        self.assertEqual(agent["ProgramArguments"], [str(app), "--export"])
        self.assertNotIn(self.host, repr(agent))
        for bad in ["bad", "bad..net", "x.org:443", "a.b/path", "user@a.b", "a.b\n"]:
            with self.assertRaises(ValueError):
                export.host_name(bad)
        self.assertEqual(self.once(), "idle")
        self.send.assert_not_called()
        with self.assertRaises(ValueError):
            export.once(self.root, self.now, initialize="other.example.org")

    def test_signed_destination(self):
        self.tick()
        before = export.load(self.root)
        with self.assertRaises(ValueError):
            export.once(self.root, self.now + 60, expected_host="other.example.org")
        self.send.assert_not_called()
        self.assertEqual(export.load(self.root), before)
        self.send.return_value = "accepted"
        self.assertEqual(export.once(self.root, self.now + 60, expected_host=self.host), "accepted")

    def test_outage_replay_and_timestamp(self):
        self.tick()
        self.send.side_effect = [export.response(400, b""), "accepted"]
        self.assertEqual(self.once(), "retry")
        self.assertEqual(self.once(119), "backoff")
        self.assertEqual(self.once(60 + 14400), "accepted")
        self.assertEqual(self.send.call_args_list[0], self.send.call_args_list[1])
        payload = self.send.call_args.args[1]
        self.assertNotIn(self.host.encode(), payload)
        self.assertNotIn(b"below", payload)
        metrics = json.loads(payload)["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
        self.assertEqual(
            [m["name"] for m in metrics], ["hangar.disk.free.bytes", "hangar.disk.transition"]
        )
        self.assertEqual(
            metrics[-1]["gauge"]["dataPoints"],
            [{"timeUnixNano": str((self.now + 60) * 10**9), "asInt": "3"}],
        )
        self.assertEqual(self.once(14500), "idle")
        self.assertEqual(self.send.call_count, 2)

    def test_stalled_transport_does_not_block_alert(self):
        started = threading.Event()
        release = threading.Event()

        def offline(*args):
            started.set()
            release.wait(5)
            return "retry"

        self.tick(free=50)
        self.send.side_effect = offline
        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(self.once)
            try:
                self.assertTrue(started.wait(2))
                with self.assertRaises(BlockingIOError):
                    self.once()
                self.tick(120)
                self.assertFalse(self.watcher.degraded)
                self.alert.assert_called_once()
                self.worker.submit.assert_called_once()
                self.assertEqual(monitor.saved(self.root).peak, 3)
            finally:
                release.set()
            self.assertEqual(task.result(), "retry")

    def test_snapshot_crossing_second(self):
        self.tick(61)
        with patch.object(export.time, "time", side_effect=[self.now + 60, self.now + 61]):
            self.assertEqual(export.once(self.root), "accepted")
        self.assertEqual(export.load(self.root)["invalid"], 0)

    def test_retry_commits_only_expired_prefix(self):
        self.tick(1, 50)
        self.tick(300, 6)
        self.send.side_effect = ["retry", "auth", "accepted"]
        for offset in [14402, 14462, 14582]:
            self.once(offset)
            state = export.load(self.root)
            self.assertEqual(state["expired"], 1)
            self.assertEqual(state["samples"], 3 if offset == 14582 else 2)
            self.assertEqual(state["events"], 1 if offset == 14582 else 0)
        self.assertEqual(self.send.call_count, 3)

    def test_large_error_does_not_acknowledge(self):
        with (
            patch.object(subprocess, "run", return_value=Mock(stdout=b"fixture")),
            patch.object(export.http.client, "HTTPSConnection") as tls,
        ):
            reply = tls.return_value.getresponse.return_value
            reply.read.return_value = b"x" * 65537
            for code, expected in ((401, "auth"), (403, "auth"), (429, "retry"), (503, "retry")):
                reply.status = code
                self.assertEqual(self.send_original(self.host, b"{}"), expected)
            reply.read.assert_not_called()
            tls.return_value.request.side_effect = export.ssl.SSLCertVerificationError()
            self.assertEqual(self.send_original(self.host, b"{}"), "certificate")
        self.assertEqual(
            export.response(
                200, b'{"partialSuccess":{"rejectedDataPoints":"0","errorMessage":"warning"}}'
            ),
            "accepted",
        )

    def test_retention_and_clock(self):
        self.tick()
        self.assertEqual(self.once(14461), "idle")
        self.assertEqual(export.load(self.root)["expired"], 2)
        with closing(monitor.connect(self.root)) as db, db:
            db.execute("INSERT INTO samples(rowid,ts,free) VALUES(42,?,1)", (self.now + 15000,))
            db.execute("INSERT INTO samples(ts,free) VALUES(?,2)", (self.now + 14900,))
            db.execute(
                "INSERT INTO events(ts,level,reason) VALUES(?, 'CANARY','CANARY')",
                (self.now + 14500,),
            )
        self.assertEqual(self.once(14910), "accepted")
        state = export.load(self.root)
        self.assertEqual((state["lost"], state["invalid"]), (39, 2))
        self.assertNotIn(b"CANARY", self.send.call_args.args[1])

    def test_bounded_batches(self):
        with closing(monitor.connect(self.root)) as db, db:
            db.executemany(
                "INSERT INTO samples VALUES(?,?,?)",
                [(self.now + i, 3 * GIB, 5 * GIB) for i in range(1, 241)],
            )
        self.assertEqual(self.once(14400), "accepted")
        self.assertEqual(export.load(self.root)["samples"], 129)
        self.assertEqual(self.once(14460), "accepted")
        self.assertEqual(export.load(self.root)["samples"], 241)
        self.assertEqual(export.load(self.root)["expired"], 0)
        self.assertEqual(self.once(14520), "idle")

    def test_brief_reader_during_incident_open(self):
        with (
            closing(monitor.connect(self.root, readonly=True)) as reader,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            reader.execute("BEGIN")
            reader.execute("SELECT max(rowid) FROM samples").fetchone()
            task = pool.submit(self.tick)
            time.sleep(0.05)
            reader.rollback()
            task.result()
        self.assertFalse(self.watcher.degraded)
        self.worker.submit.assert_called_once()
        self.assertEqual(self.once(), "accepted")

    def test_delayed_transition_and_exact_expiry(self):
        with closing(monitor.connect(self.root)) as db, db:
            db.executemany(
                "INSERT INTO events(ts,level,reason) VALUES(?,?,?)",
                [
                    (self.now + 200, "resolved", "private"),
                    (self.now + 100, "warning", "private"),
                    (self.now + 99, "critical", "private"),
                ],
            )
        self.once(14500)
        data = json.loads(self.send.call_args.args[1])
        points = data["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]["gauge"]["dataPoints"]
        self.assertEqual([p["asInt"] for p in points], ["0", "1"])
        self.assertEqual(export.load(self.root)["expired"], 1)

    def test_recreated_db(self):
        self.tick()
        self.once()
        (self.root / "health.sqlite3").rename(self.root / "previous")
        self.tick(120, 50)
        self.assertEqual(self.once(120), "idle")
        self.assertEqual(export.load(self.root)["resets"], 1)
        self.tick(180, 50)
        self.assertEqual(self.once(180), "accepted")

    def test_failed_state_commit_can_duplicate(self):
        self.tick()
        with (
            patch.object(export.inventory, "write_json", side_effect=OSError(28, "full")),
            self.assertRaises(OSError),
        ):
            self.once()
        self.assertEqual(self.once(), "accepted")
        self.assertEqual(self.send.call_args_list[0], self.send.call_args_list[1])

    def test_malformed_partial(self):
        for field in ({"errorMessage": 42}, {"rejectedDataPoints": str(2**63)}):
            body = json.dumps({"partialSuccess": field}).encode()
            self.assertEqual(export.response(200, body), "rejected")

    def test_response(self):
        for code, body, outcome in [
            (200, b"{}", "accepted"),
            (200, b"not json", "rejected"),
            (401, b"", "auth"),
            (403, b"", "auth"),
            (302, b"", "rejected"),
            (400, b"", "retry"),
            (500, b"", "retry"),
            (413, b"", "rejected"),
            (429, b"", "retry"),
            (503, b"", "retry"),
            (200, b'{"partialSuccess":{"rejectedDataPoints":"1"}}', "partial"),
        ]:
            self.assertEqual(export.response(code, body), outcome)
        self.tick()
        self.send.return_value = "partial"
        self.assertEqual(self.once(), "partial")
        self.assertEqual(self.once(), "idle")
        self.assertEqual(export.load(self.root)["partial"], 1)

    def test_host_bound_keychain_and_no_redirect(self):
        with (
            patch.object(subprocess, "run", return_value=Mock(stdout=b"fixture-only\n")) as key,
            patch.object(export.http.client, "HTTPSConnection") as tls,
        ):
            reply = tls.return_value.getresponse.return_value
            reply.status = 302
            reply.read.return_value = b""
            self.assertEqual(self.send_original(self.host, b"{}"), "rejected")
            tls.assert_called_once()
            self.assertIn(self.host, key.call_args.args[0])
            self.assertNotIn("fixture-only", repr(key.call_args))
            self.assertEqual(tls.return_value.request.call_args.args, ("POST", export.ROUTE))
            self.assertTrue(tls.call_args.kwargs["context"].check_hostname)
            key.side_effect = subprocess.TimeoutExpired("fixture", 3)
            self.assertEqual(self.send_original(self.host, b"{}"), "auth")
            tls.assert_called_once()

    send_original = staticmethod(export.send)


class Dashboard(unittest.TestCase):
    def test_queries(self):
        path = Path(__file__).resolve().parents[1] / "integrations/openobserve/dashboard.json"
        dashboard = json.loads(path.read_text())
        self.assertEqual(dashboard["version"], 8)
        self.assertEqual(len(dashboard["tabs"]), 2)
        with closing(sqlite3.connect(":memory:")) as db:
            for tab in dashboard["tabs"]:
                for panel in tab["panels"]:
                    query = panel["queries"][0]
                    stream = query["fields"]["stream"]
                    db.execute(f'CREATE TABLE "{stream}"(_timestamp,value,telemetry_synthetic)')
                    db.executemany(
                        f'INSERT INTO "{stream}" VALUES(?,?,?)',
                        [(1, 2, "false"), (1, 2, "false"), (2, 1, "true")],
                    )
                    self.assertEqual(db.execute(query["query"]).fetchall(), [(1, 2)])
