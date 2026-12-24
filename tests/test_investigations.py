import base64
import hashlib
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

from evals import isolation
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

    def test_default_features_stay_disabled(self):
        # Codex 0.180.0 enables these by default.
        args = luna.command("codex", "schema")
        for name in ("external_agent_memory_import", "incremental_exec_tools", "statsig_gates"):
            with self.subTest(name=name):
                self.assertEqual(args[args.index(name) - 1], "--disable")

    def test_cli_drift_stops_before_authentication(self):
        binary = self.root / ".local/bin/codex"
        auth = self.root / ".codex/auth.json"
        for path in (binary, auth):
            path.parent.mkdir(parents=True)
            path.touch(mode=0o600)
        features = b"synthetic features"
        version = luna.VERSION.encode() + b"\n"
        cases = {
            "cli_version": [b"codex-cli 0.0.0\n"],
            "feature_drift": [version, b"drift"],
            # Matching output reaches the login link and usage check.
            "usage_unverified": [version, features, {}],
        }
        for code, outputs in cases.items():
            cwd = self.root / code / "work"
            cwd.mkdir(parents=True)
            with (
                self.subTest(code=code),
                patch.object(luna.Path, "home", return_value=self.root),
                patch.object(luna, "FEATURES", hashlib.sha256(features).hexdigest()),
                patch.object(luna, "run", side_effect=outputs) as run,
                self.assertRaisesRegex(luna.Unavailable, code),
            ):
                luna.preflight(cwd, threading.Event())
            self.assertEqual(run.call_count, len(outputs))
            linked = (cwd.parent / "profile/auth.json").is_symlink()
            self.assertEqual(linked, code == "usage_unverified")

    def test_isolation_fixture_stops_on_cli_drift(self):
        with (
            patch.object(luna, "verify", side_effect=luna.Unavailable("feature_drift")),
            patch.object(luna, "run") as run,
            self.assertRaisesRegex(luna.Unavailable, "feature_drift"),
        ):
            isolation.qualify()
        run.assert_not_called()

    def test_child_has_no_execution_environment(self):
        # Otherwise a patch reveals paths and whether file contents match.
        with patch.dict(os.environ, CODEX_EXEC_SERVER_URL="ws://127.0.0.1:1"):
            env = luna.run(["/usr/bin/env"], self.root, threading.Event()).decode().splitlines()
        self.assertIn("CODEX_EXEC_SERVER_URL=none", env)

    def test_isolation_fixture_checks_each_reply_and_the_schema(self):
        outputs = [
            {"type": "custom_tool_call_output", "call_id": f"call_{i}", "output": text}
            for i, (_, text) in enumerate(isolation.ATTEMPTS)
        ]
        leak = "Failed to find expected lines in /private/tmp/synthetic/target"
        disabled = {
            "type": "error",
            "message": "Code Mode is unavailable because code-mode host is disabled.",
        }
        answer = {"type": "agent_message", "text": '{"ranked":["pause_writes"]}'}
        encoded = base64.b64encode(isolation.IMAGE).decode()
        image = {"type": "input_image", "image_url": "https://example.invalid/image"}
        attachments = {
            "attachment": {"type": "message", "role": "user", "content": [image]},
            "encoded image": {"type": "message", "role": "user", "content": encoded},
        }

        def qualify(fault=None, clean=False):
            exchanges = []

            def exchange(binary, cwd, replies):
                exchanges.append(replies)
                schema = json.dumps(evidence.request(isolation.PACKET)[1])
                attempted = len(replies) > 1
                if fault == "schema" and attempted:
                    schema = "{}"
                (cwd / "response.json").write_text(schema)
                requests = [{"input": outputs[:i]} for i in range(len(replies))]
                if fault == "reply" and attempted:
                    # Only the immediate reply leaks. Later requests look clean.
                    i = len(outputs) - 2
                    requests[i + 1]["input"] = [*outputs[:i], {**outputs[i], "output": leak}]
                if fault in attachments and attempted != clean:
                    # Every rejection is still correct. Later requests look clean.
                    request = requests[0 if clean else -2]
                    request["input"] = [*request["input"], attachments[fault]]
                items = [disabled, *([{"type": "tool_call"}] if attempted else []), answer]
                events = [{"type": "item.completed", "item": item} for item in items]
                events.append({"type": "turn.completed"})
                return requests, "\n".join(map(json.dumps, events)).encode()

            with (
                patch.object(luna, "verify", return_value="codex"),
                patch.object(isolation, "exchange", exchange),
                redirect_stdout(io.StringIO()),
            ):
                try:
                    isolation.qualify()
                finally:
                    self.assertEqual(len(exchanges), 1 if fault and not clean else 2)

        qualify()
        for fault, message in (("reply", "not rejected"), ("schema", "Files changed")):
            with self.subTest(fault=fault), self.assertRaisesRegex(RuntimeError, message):
                qualify(fault)
        for fault in attachments:
            for clean in (False, True):
                with (
                    self.subTest(fault=fault, clean=clean),
                    self.assertRaisesRegex(RuntimeError, "Image content"),
                ):
                    qualify(fault, clean)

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
