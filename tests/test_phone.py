import io
import json
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from hangar import __main__ as cli
from hangar import investigations, luna, macos, phone
from hangar.engine import GIB, State


class Delivery(unittest.TestCase):
    def test_transport(self):
        for status in (b"200", b"302", b"429", b"500"):
            with patch.object(
                subprocess,
                "run",
                side_effect=[Mock(stdout=b"fixture_token\n"), Mock(stdout=status)],
            ) as run:
                self.assertEqual(phone.publish("test"), status == b"200")
                self.assertEqual(run.call_count, 2)
                lookup, post = run.call_args_list
                self.assertNotIn("fixture_token", repr(lookup.args) + repr(post.args))
                self.assertEqual(
                    json.loads(post.kwargs["input"]),
                    {"topic": "fixture_token", "title": "Hangar 3-5", "message": "test"},
                )
                self.assertEqual(post.args[0][-1], "https://ntfy.sh/")
                self.assertEqual(post.args[0][1], "--disable")
                self.assertNotIn("--location", post.args[0])
                self.assertEqual(post.kwargs["env"], {})
                self.assertLessEqual(post.kwargs["timeout"], 6)

    def test_failure_and_shutdown(self):
        for effects in (
            [OSError("CANARY")],
            [Mock(stdout=b"bad/topic")],
            [Mock(stdout=b"fixture"), subprocess.TimeoutExpired("CANARY", 6)],
        ):
            with patch.object(subprocess, "run", side_effect=effects) as run:
                with redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()) as out:
                    self.assertFalse(phone.publish("test"))
                self.assertEqual(err.getvalue() + out.getvalue(), "")
                self.assertEqual(run.call_count, len(effects))
        stop = threading.Event()

        def cancel(*args, **kwargs):
            stop.set()
            return Mock(stdout=b"fixture")

        with patch.object(subprocess, "run", side_effect=cancel) as run:
            self.assertFalse(phone.publish("test", stop))
            run.assert_called_once()

    def test_opt_in(self):
        self.assertNotIn(b"--ntfy", cli.plist(luna=True))
        args = plistlib.loads(cli.plist(luna=True, ntfy=True))["ProgramArguments"]
        self.assertEqual(args[-3:], ["watch", "--luna", "--ntfy"])
        for command in ("watch", "plist"):
            with (
                patch.object(sys, "argv", ["hangar", command, "--ntfy"]),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit),
            ):
                cli.main()
        with (
            patch.object(sys, "argv", ["hangar", "test-notification", "--ntfy"]),
            patch.object(phone, "publish", return_value=True) as send,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cli.main(), 0)
            send.assert_called_once()
            self.assertIn("Test", send.call_args.args[0])


class Outcomes(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = State()
        self.state.observe(int(time.time()), 5 * GIB)
        self.messages = []
        self.worker = investigations.Investigator(
            self.root, self.messages.append, self.messages.append, ntfy=True
        )
        self.addCleanup(self.worker.close)
        self.enterContext(patch.object(macos, "available", return_value=40 * GIB))
        self.ask = self.enterContext(
            patch.object(luna, "investigate", return_value=["pause_writes", "compare_history"])
        )
        self.send = self.enterContext(patch.object(phone, "publish", return_value=True))

    def test_success_and_restart(self):
        def check_order(message, stop):
            self.assertIn("ready", self.messages[0])
            self.assertIn("CRITICAL · 5.00 GiB", message)
            self.assertIn("Pause optional", message)
            self.assertNotIn("Compare free", message)
            return False

        self.send.side_effect = check_order
        self.worker.handle(self.state, "opening")
        self.assertEqual(investigations.latest(self.root)[1], "ready")
        self.worker.close()
        other = investigations.Investigator(
            self.root, self.messages.append, self.messages.append, ntfy=True
        )
        self.addCleanup(other.close)
        other.handle(self.state, "opening")
        self.send.assert_called_once()

    def test_invalid_output_and_failed_save(self):
        self.ask.return_value = ["CANARY"]
        self.worker.handle(self.state, "opening")
        self.assertIn("unavailable", self.send.call_args.args[0])
        self.assertNotIn("CANARY", self.send.call_args.args[0])
        with (
            patch.object(investigations, "finish", side_effect=sqlite3.OperationalError),
            self.assertRaises(sqlite3.OperationalError),
        ):
            self.worker.handle(self.state, "critical")
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("could not be saved", self.send.call_args.args[0])

    def test_cancelled_and_disabled(self):
        self.worker.ntfy = False
        self.worker.handle(self.state, "opening")
        self.worker.ntfy = True

        def cancel(packet, stop):
            stop.set()
            raise luna.Unavailable("cancelled")

        self.ask.side_effect = cancel
        self.worker.handle(self.state, "critical")
        self.send.assert_not_called()
