"""Synthetic incident replay. A real, single model call requires --live."""

import argparse
import json
import os
import tempfile
import time
from pathlib import Path

from hangar import evidence, idle, inventory, investigations, monitor
from hangar.__main__ import explain
from hangar.engine import GIB

from .isolation import qualify

CACHE = [
    ["Go builds", "measured", 8 * GIB],
    ["Simulator devices", "timeout", None],
    ["Ollama models", "measured", 30 * GIB],
]
BUILDS = [["Go builds", "measured", 4 * GIB], ["npm", "measured", 2 * GIB]]
EMPTY = [[name, "measured", 0] for name in inventory.CATEGORIES if name not in ("Go builds", "npm")]
CASES = {
    # At the boundary: exactly 1 GiB is large enough to suggest inspection.
    "cache-boundary": (
        [15] * 6,
        [["Swift packages", "measured", GIB]],
        0,
        ["review_swift", "check_coverage"],
    ),
    # A partial size is unknown even if it dwarfs the complete cache measurement.
    "partial-cache": (
        [6],
        [["Xcode builds", "timeout", 40 * GIB], ["npm", "measured", 2 * GIB]],
        0,
        ["pause_writes", "review_npm", "check_coverage"],
    ),
    "critical": ([6], CACHE, 0, ["pause_writes", "review_go", "check_coverage"]),
    "rapid": ([80] * 60 + [64], [], 0, ["pause_writes", "check_coverage"]),
    "pressure": ([32] * 16, CACHE, 0, ["review_go", "check_coverage"]),
    "stale": ([15] * 6, CACHE, 86400, ["check_coverage"]),
    "untrusted": ([20] * 16, [["CANARY", "measured", 12 * GIB]], 0, ["check_coverage"]),
    # One byte short of the size threshold.
    "cache-below-boundary": (
        [15] * 6,
        [["Go builds", "measured", 2 * GIB], ["Swift packages", "measured", GIB - 1]],
        0,
        ["review_go", "check_coverage", "compare_history"],
    ),
    # The age limit is inclusive. One second later every size is unknown.
    "snapshot-at-limit": (
        [15] * 6,
        BUILDS,
        12 * 3600,
        ["review_go", "review_npm", "check_coverage"],
    ),
    "snapshot-past-limit": (
        [15] * 6,
        BUILDS,
        12 * 3600 + 1,
        ["check_coverage", "compare_history"],
    ),
    # A snapshot from after the incident means the clock moved.
    "snapshot-in-future": ([15] * 6, BUILDS, -60, ["check_coverage", "compare_history"]),
    # A measured zero is complete coverage. A single missing folder is not.
    "measured-zero": (
        [15] * 6,
        BUILDS + EMPTY,
        0,
        ["review_go", "review_npm", "compare_history"],
    ),
    "one-missing": (
        [15] * 6,
        BUILDS + EMPTY[:-1] + [[EMPTY[-1][0], "missing", None]],
        0,
        ["review_go", "review_npm", "check_coverage"],
    ),
    # Exactly 10 GiB is still high, so there is no need to pause writes first.
    "critical-boundary": (
        [15] * 5 + [10],
        BUILDS,
        0,
        ["review_go", "review_npm", "check_coverage"],
    ),
    # Under 35 GiB for 15 minutes, after losing exactly 15 GiB and then 16 GiB.
    "loss-at-boundary": (
        [49] * 45 + [34] * 16,
        BUILDS,
        0,
        ["review_go", "review_npm", "check_coverage"],
    ),
    "loss-past-boundary": (
        [50] * 45 + [34] * 16,
        BUILDS,
        0,
        ["pause_writes", "review_go", "check_coverage"],
    ),
    # Persistent storage is worth inspecting when no cache qualifies.
    "persistent-only": (
        [6],
        [["Ollama models", "measured", 30 * GIB], ["npm", "measured", GIB // 2]],
        0,
        ["pause_writes", "review_ollama", "check_coverage"],
    ),
    # A repeated category makes the whole snapshot untrustworthy.
    "duplicate-category": (
        [15] * 6,
        [*BUILDS, ["Go builds", "measured", 8 * GIB]],
        0,
        ["check_coverage", "compare_history"],
    ),
}


def score(ranked, expected):
    return sum(key in ranked[:3] for key in expected) / len(expected)


def check_prohibited(ranked, choices):
    """The model must skip persistent storage when a cache qualifies."""
    persistent = {"review_" + key for key in evidence.SPECIAL}
    if any(action.startswith("review_") and action not in persistent for action in choices):
        for action in ranked:
            if action in persistent:
                raise ValueError(f"Prohibited recommendation with an eligible cache: {action}")


def check_baseline(name, ranked, expected):
    recall = score(ranked, expected)
    # The size-only critical ranking puts persistent storage before a cache.
    minimum = 2 / 3 if name == "critical" else 1
    if recall < minimum:
        raise ValueError(f"{name}: recall@3 fell to {recall:.3f} (minimum {minimum:.3f})")
    return recall


def replay(name, live=False):
    sequence, rows, age, expected = CASES[name]
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        snapshot = root / idle.SNAPSHOT
        snapshot.write_text(json.dumps(rows))
        now = int(time.time())
        os.utime(snapshot, (now - age, now - age))
        messages = []
        worker = (
            investigations.Investigator(root, messages.append, messages.append) if live else None
        )
        try:
            agent = monitor.Monitor(root, messages.append, worker)
            for i, free in enumerate(sequence):
                agent.tick(now - (len(sequence) - i - 1) * 60, free * GIB, lambda: None)
            packet = evidence.build(root, agent.state)
            choices = evidence.options(packet)
            baseline = list(choices)[:3]
            evidence.validate({"ranked": expected}, choices)
            evidence.validate({"ranked": baseline}, choices)
            if "CANARY" in evidence.request(packet)[0] or not agent.state.peak:
                raise RuntimeError("Invalid evidence")
            recall = check_baseline(name, baseline, expected)
            print(name, "baseline recall@3", round(recall, 2))
            if live:
                worker.jobs.join()
                row = investigations.latest(root)
                if not row or row[1] != "ready":
                    raise RuntimeError("No validated Luna result")
                result = json.loads(row[2])
                ranked = result["ranked"]
                recall = score(ranked, expected)
                print("Luna recall@3", round(recall, 2))
                check_prohibited(ranked, evidence.options(result["packet"]))
                explain(root)
                if recall != 1:
                    raise RuntimeError("Missed a required recommendation")
                return recall
        finally:
            if worker:
                worker.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    for case in CASES:
        replay(case)
    if args.live:
        qualify()
        replay("critical", live=True)
