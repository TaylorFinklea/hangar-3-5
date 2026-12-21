"""Compare reviewed Luna measurements. Only --live may invoke a model."""

import argparse
import hashlib
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from . import disk, growth
from .isolation import configured_model, qualify

REPORT = Path("evals/results/luna.json")
MODEL_FILES = ("hangar/evidence.py", "hangar/luna.py")
TRIAL_FILES = ("evals/disk.py", "evals/growth.py")
METRICS = {"critical/recall"} | {
    f"{case}/{arm}/{metric}"
    for case in ("regrowth", "persistent-only")
    for arm in ("size", "history")
    for metric in ("first", "recall")
}


def git(*args):
    return subprocess.check_output(["git", *args])


def fingerprint(paths, base=None):
    digest = hashlib.sha256()
    for path in paths:
        data = git("show", f"{base}:{path}") if base else Path(path).read_bytes()
        digest.update(hashlib.sha256(data).digest())
    return digest.hexdigest()


def record():
    revision = fingerprint(MODEL_FILES)
    dataset = fingerprint(TRIAL_FILES)
    qualify()
    scores = {"critical/recall": disk.replay("critical", live=True)}
    scores.update(growth.run(live=True))
    if revision != fingerprint(MODEL_FILES) or dataset != fingerprint(TRIAL_FILES):
        raise ValueError("Source changed during evaluation")
    result = {
        "date": datetime.now(UTC).isoformat(),
        "model": configured_model(),
        "prompt_and_adapter": revision,
        "dataset": dataset,
        "cost": "included",
        "scores": scores,
    }
    validate(result, revision, dataset)
    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")


def validate(report, revision, dataset):
    if (
        not isinstance(report, dict)
        or set(report) != {"date", "model", "prompt_and_adapter", "dataset", "cost", "scores"}
        or report["prompt_and_adapter"] != revision
        or report["dataset"] != dataset
        or report["cost"] != "included"
        or not isinstance(report["model"], str)
        or not report["model"]
    ):
        raise ValueError("Missing or incompatible Luna evidence")
    datetime.fromisoformat(report["date"])
    scores = report["scores"]
    if not isinstance(scores, dict) or set(scores) != METRICS:
        raise ValueError("Incomplete Luna comparison")
    for key, value in scores.items():
        allowed = (0, 1) if key.endswith("/first") else (0, 1 / 3, 2 / 3, 1)
        if type(value) not in (int, float) or value not in allowed:
            raise ValueError("Invalid Luna score")
    return scores


def check(base):
    # GitHub tests a PR merge commit. Its first parent is the protected base.
    previous = fingerprint(MODEL_FILES, base)
    current = fingerprint(MODEL_FILES)
    old = json.loads(git("show", f"{base}:{REPORT}")) if git("ls-tree", base, str(REPORT)) else None
    new = json.loads(REPORT.read_text()) if REPORT.exists() else None
    if current == previous and old == new:
        return
    dataset = fingerprint(TRIAL_FILES)
    scores = validate(new, current, dataset)
    if new["model"] != configured_model():
        raise ValueError("Luna model mismatch")
    if current == previous and (old is None or old["dataset"] != dataset):
        # Seed the first baseline or remeasure changed fixtures in a separate PR.
        return
    baseline = validate(old, previous, dataset)
    for key in sorted(METRICS):
        if scores[key] < baseline[key]:
            raise ValueError(f"Luna regression: {key}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--base")
    mode.add_argument("--live", action="store_true")
    args = parser.parse_args()
    if args.live:
        record()
    else:
        check(args.base)
