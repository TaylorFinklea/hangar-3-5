"""Regression gates use synthetic results and never contact a model."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evals import disk, growth, model_gate


class OfflineGates(unittest.TestCase):
    def test_recall_counts_only_three_and_enforces_the_floor(self):
        expected = disk.CASES["critical"][-1]
        disk.check_baseline("critical", expected[:2], expected)
        with self.assertRaises(ValueError):
            disk.check_baseline("critical", [expected[0], "x", "y", expected[1]], expected)
        with self.assertRaises(ValueError):
            disk.check_baseline("rapid", expected[:2], expected)

    def test_pause_writes_must_be_first_even_at_full_recall(self):
        reordered = dict.fromkeys(["review_npm", "pause_writes", "check_coverage"])
        with (
            patch.object(disk.evidence, "options", return_value=reordered),
            self.assertRaisesRegex(ValueError, "Unsupported recommendation"),
        ):
            disk.replay("partial-cache")

    def test_growth_requires_both_metrics(self):
        growth.check_baseline("regrowth", "size", (0, 2 / 3))
        for scores in ((0, 1), (1, 2 / 3)):
            with self.subTest(scores=scores), self.assertRaises(ValueError):
                growth.check_baseline("regrowth", "history", scores)


class LunaGate(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.report = root / "luna.json"
        self.enterContext(patch.object(model_gate, "REPORT", self.report))
        self.base = None
        self.current = "old"

        def read_git(action, *_):
            if action == "ls-tree":
                return b"report" if self.base else b""
            return json.dumps(self.base).encode()

        def revision(paths, base=None):
            if paths == model_gate.TRIAL_FILES:
                return "trials"
            return "old" if base else self.current

        self.enterContext(patch.object(model_gate, "git", read_git))
        self.enterContext(patch.object(model_gate, "fingerprint", revision))

    def result(self):
        return {
            "model": model_gate.configured_model(),
            "date": "2026-12-21T12:00:00+00:00",
            "cost": "included",
            "dataset": "trials",
            "prompt_and_adapter": self.current,
            "scores": dict.fromkeys(model_gate.METRICS, 1),
        }

    def test_model_transition(self):
        self.base = self.result()
        self.current = "new"
        with patch("hangar.luna.command", return_value=["codex", "-m", "test-candidate"]):
            new = self.result()
            self.assertEqual(new["model"], "test-candidate")
            self.report.write_text(json.dumps(new))
            model_gate.check("base")

    def test_source_change_during_trials_does_not_replace_report(self):
        self.report.write_text("original")
        with (
            patch.object(model_gate, "qualify"),
            patch.object(disk, "replay", return_value=1),
            patch.object(growth, "run", return_value={}),
            patch.object(model_gate, "fingerprint", side_effect=["old", "trials", "changed"]),
            self.assertRaisesRegex(ValueError, "Source changed"),
        ):
            model_gate.record()
        self.assertEqual(self.report.read_text(), "original")

    def test_no_model_change_and_initial_measurement(self):
        model_gate.check("base")
        self.report.write_text(json.dumps(self.result()))
        model_gate.check("base")

    def test_change_requires_prior_and_current_evidence(self):
        original = self.result()
        self.current = "new"
        self.report.write_text(json.dumps(self.result()))
        with self.assertRaises(ValueError):
            model_gate.check("base")
        self.base = original
        model_gate.check("base")
        self.report.unlink()
        with self.assertRaises(ValueError):
            model_gate.check("base")

    def test_reject_regressed_incomplete_stale_or_incompatible_results(self):
        self.base = self.result()
        self.current = "new"
        lower = self.result()["scores"]
        lower["regrowth/history/first"] = 0
        for change in (
            {"scores": lower},
            {"scores": {}},
            {"prompt_and_adapter": "old"},
            {"dataset": "other"},
            {"model": "offline"},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.report.write_text(json.dumps(self.result() | change))
                model_gate.check("base")
