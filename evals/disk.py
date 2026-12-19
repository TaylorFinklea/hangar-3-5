"""Synthetic incident replay. A real, single model call requires --live."""

import argparse
import json
import os
import tempfile
import time
from pathlib import Path

from hangar import evidence, idle, investigations, monitor
from hangar.__main__ import explain
from hangar.engine import GIB

from .isolation import qualify

CACHE = [
    ["Go builds", "measured", 8 * GIB],
    ["Simulator devices", "timeout", None],
    ["Ollama models", "measured", 30 * GIB],
]
CASES = {
    "critical": ([6], CACHE, 0, ["pause_writes", "review_go", "check_coverage"]),
    "rapid": ([80] * 60 + [64], [], 0, ["pause_writes", "check_coverage"]),
    "pressure": ([32] * 16, CACHE, 0, ["review_go", "check_coverage"]),
    "stale": ([15] * 6, CACHE, 86400, ["check_coverage"]),
    "untrusted": ([20] * 16, [["CANARY", "measured", 12 * GIB]], 0, ["check_coverage"]),
}


def score(ranked, expected):
    return sum(key in ranked for key in expected) / len(expected)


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
            if "CANARY" in evidence.request(packet)[0] or not agent.state.peak:
                raise RuntimeError("Invalid evidence")
            print(name, "baseline recall@3", round(score(baseline, expected), 2))
            if live:
                worker.jobs.join()
                row = investigations.latest(root)
                if not row or row[1] != "ready":
                    raise RuntimeError("No validated Luna result")
                ranked = json.loads(row[2])["ranked"]
                print("Luna recall@3", round(score(ranked, expected), 2))
                explain(root)
                if score(ranked, expected) != 1:
                    raise RuntimeError("Missed a required recommendation")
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
