"""Regression gates use synthetic results and never contact a model."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from evals import disk, growth, model_gate
from hangar import evidence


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

    def test_pressure_prohibition_is_separate_from_recall(self):
        required = ["check_coverage", "review_go"]
        for extra, prohibited in (("review_ollama", True), ("compare_history", False)):
            ranked = [*required, extra]
            self.assertEqual(disk.score(ranked, disk.CASES["pressure"][-1]), 1)
            with (
                self.subTest(extra=extra),
                patch("hangar.macos.available", return_value=40 * disk.GIB),
                patch("hangar.luna.investigate", return_value=ranked) as model,
                redirect_stdout(io.StringIO()) as output,
            ):
                if prohibited:
                    with self.assertRaisesRegex(ValueError, "Prohibited.*review_ollama"):
                        disk.replay("pressure", live=True)
                else:
                    self.assertEqual(disk.replay("pressure", live=True), 1)
                model.assert_called_once()
                self.assertIn("Luna recall@3 1.0", output.getvalue())

    def test_persistent_storage_allowed_without_an_eligible_cache(self):
        ranked = disk.CASES["persistent-only"][-1]
        with (
            patch("hangar.macos.available", return_value=40 * disk.GIB),
            patch("hangar.luna.investigate", return_value=ranked),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(disk.replay("persistent-only", live=True), 1)

    def test_growth_rejects_persistent_inspection_with_eligible_cache(self):
        ranked = ["pause_writes", "review_ollama", "check_coverage"]
        with (
            patch.object(growth, "qualify"),
            patch("hangar.luna.investigate", return_value=ranked),
            redirect_stdout(io.StringIO()) as output,
            self.assertRaisesRegex(ValueError, "Prohibited.*review_ollama"),
        ):
            growth.run(live=True)
        self.assertIn("regrowth size Luna first-hit, recall@3 (0, 0.666", output.getvalue())

    def test_growth_requires_both_metrics(self):
        growth.check_baseline("regrowth", "size", (0, 2 / 3))
        for scores in ((0, 1), (1, 2 / 3)):
            with self.subTest(scores=scores), self.assertRaises(ValueError):
                growth.check_baseline("regrowth", "history", scores)


class RankingPrompt(unittest.TestCase):
    """Check the request contract. Whether a model follows it needs a live evaluation."""

    def split(self, packet):
        prompt, schema = evidence.request(packet)
        text, _, data = prompt.rpartition("\n")
        sent, allowed = json.loads(data)
        self.assertEqual(sent, packet)
        self.assertEqual(allowed, list(evidence.options(packet)))
        self.assertEqual(schema["properties"]["ranked"]["items"]["enum"], allowed)
        return " ".join(text.split())

    def test_states_the_key_ranking_rules(self):
        text = self.split(growth.fixture("regrowth")[1])
        self.assertTrue(text.startswith("Dispatched investigator: task disk (tier: Light, "))
        for rule in (
            "No tools, files, commands, changes or delegation.",
            "does not indicate priority",
            "descending change_mib",
            (
                "If no cache has a qualifying change_mib, "
                "rank all cache reviews in descending allocated_mib."
            ),
            (
                "If any cache review is permitted, "
                "persistent reviews are ineligible regardless of size."
            ),
            "If only persistent reviews are permitted, rank them in descending allocated_mib",
            "Changes cannot establish cause or reclaimable space.",
        ):
            with self.subTest(rule=rule):
                self.assertIn(rule, text)

    def test_only_history_distinguishes_the_paired_requests(self):
        regrowth_size, regrowth_history = growth.fixture("regrowth")
        steady_size, steady_history = growth.fixture("persistent-only")
        self.assertEqual(evidence.request(regrowth_size), evidence.request(steady_size))
        self.assertNotEqual(evidence.request(regrowth_history), evidence.request(steady_history))
        self.assertNotIn("change_mib", regrowth_size)
        self.assertEqual(regrowth_history["change_mib"]["go"], 4096)
        self.assertEqual(steady_history["change_mib"]["go"], 0)
        packets = (regrowth_size, regrowth_history, steady_history)
        self.assertEqual(len({self.split(packet) for packet in packets}), 1)


class RejectionReasons(unittest.TestCase):
    SENTINEL = "CANARY-model-text"
    PAUSE = "pause_writes"
    DISABLED = "Code Mode is unavailable because code-mode host is disabled."
    # Reason, fixed message, synthetic answers.
    REJECTED = (
        (
            "InvalidResponseShape",
            "Invalid response",
            ([SENTINEL], {}, {"ranked": [PAUSE], SENTINEL: SENTINEL}),
        ),
        ("RankedNotList", "Unsupported recommendation", ({"ranked": SENTINEL}, {"ranked": None})),
        (
            "InvalidRankedCount",
            "Unsupported recommendation",
            ({"ranked": []}, {"ranked": [SENTINEL] * 4}),
        ),
        (
            "NonStringAction",
            "Unsupported recommendation",
            ({"ranked": [PAUSE, {SENTINEL: SENTINEL}]}, {"ranked": [PAUSE, 1]}),
        ),
        ("UnsupportedAction", "Unsupported recommendation", ({"ranked": [PAUSE, SENTINEL]},)),
        ("DuplicateAction", "Unsupported recommendation", ({"ranked": [PAUSE, PAUSE]},)),
        ("PauseWritesNotFirst", "Unsupported recommendation", ({"ranked": ["review_go", PAUSE]},)),
    )

    def raw(self, text):
        items = (
            {"type": "error", "message": self.DISABLED},
            {"type": "reasoning", "text": self.SENTINEL},
            {"type": "agent_message", "text": text},
        )
        events = [{"type": "item.completed", "item": item} for item in items]
        return "\n".join(map(json.dumps, [*events, {"type": "turn.completed"}])).encode()

    def test_validation_names_each_reason_and_keeps_messages(self):
        choices = evidence.options(growth.fixture("regrowth")[1])
        for reason, message, answers in self.REJECTED:
            for answer in answers:
                with self.subTest(reason=reason, answer=answer):
                    with self.assertRaises(ValueError) as caught:
                        evidence.validate(answer, choices)
                    self.assertEqual(type(caught.exception).__name__, reason)
                    self.assertEqual(str(caught.exception), message)
        good = [self.PAUSE, "review_go", "check_coverage"]
        self.assertIs(evidence.validate({"ranked": good}, choices), good)
        del choices[self.PAUSE]
        self.assertEqual(evidence.validate({"ranked": good[1:]}, choices), good[1:])

    def test_growth_reports_only_the_reason_without_retry(self):
        def good(cache):
            return self.raw(json.dumps({"ranked": [self.PAUSE, cache, "check_coverage"]}))

        cases = [
            (reason, message, json.dumps(answer))
            for reason, message, answers in self.REJECTED
            for answer in answers
        ]
        cases.append(("JSONDecodeError", "Expecting value", self.SENTINEL))
        for reason, message, text in cases:
            # Only the regrowth history arm fails. The second pair is the good control.
            replies = [good("review_go"), self.raw(text), *[good("review_xcode")] * 2]
            with (
                self.subTest(reason=reason, text=text),
                patch.object(growth, "qualify"),
                patch("hangar.luna.preflight", return_value="codex"),
                patch("hangar.macos.available", return_value=40 * disk.GIB),
                patch("hangar.luna.run", side_effect=replies) as model,
                redirect_stdout(io.StringIO()) as output,
            ):
                with self.assertRaises(SystemExit) as stopped:
                    growth.run(live=True)
                self.assertEqual(stopped.exception.code, 1)
                self.assertEqual(model.call_count, 4)
                lines = output.getvalue().splitlines()
                self.assertEqual(
                    [line for line in lines if "rules" not in line],
                    [
                        f"regrowth history {reason} incomplete pair, no retry",
                        "persistent-only Luna first-hit, recall@3 without/with history "
                        "[(1, 1.0), (1, 1.0)]",
                        "Invalid or unsupported outputs rejected: 1",
                    ],
                )
                self.assertNotIn(self.SENTINEL, output.getvalue())
                self.assertNotIn(message, output.getvalue())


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
