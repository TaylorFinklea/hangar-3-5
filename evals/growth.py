"""Paired synthetic trials. No watcher, real storage scan or notification."""

import argparse
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from hangar import evidence, history, inventory, luna
from hangar.engine import GIB, State

from .disk import check_prohibited, score
from .isolation import qualify


def fixture(name):
    now = int(time.time())
    state = State()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        old = [
            ["Go builds", "measured", (1 if name == "regrowth" else 5) * GIB],
            ["Xcode builds", "measured", 12 * GIB],
            ["Ollama models", "measured", 10 * GIB],
        ]
        current = [
            ["Go builds", "measured", 5 * GIB],
            ["Xcode builds", "measured", 12 * GIB],
            ["Ollama models", "measured", 30 * GIB],
        ]
        history.save(root, old, 36 * GIB)
        _, record = history.read(root / history.HISTORY)
        earlier = (now - 21600) * 10**9
        os.utime(root / history.SNAPSHOT, ns=(earlier, earlier))
        record["latest"]["stamp"] = earlier
        inventory.write_json(root / history.HISTORY, record)
        history.save(root, current, 12 * GIB)
        state.observe(int(time.time()) + 900, 6 * GIB)
        packet = evidence.build(root, state)
        if (
            packet["change_mib"]["go"] != (4096 if name == "regrowth" else 0)
            or packet["idle_free_change_mib"] != -24 * 1024
        ):
            raise ValueError("Invalid comparison fixture")
        without = {
            k: v
            for k, v in packet.items()
            if k not in ("change_mib", "gap_seconds", "idle_free_change_mib")
        }
        if evidence.options(packet) != evidence.options(without):
            raise ValueError("Mismatched trial choices")
        return without, packet


def rules(packet):
    changes = packet.get("change_mib", {})
    caches = [
        k
        for k in packet["allocated_mib"]
        if k not in evidence.SPECIAL and "review_" + k in evidence.options(packet)
    ]
    key = max(
        caches,
        key=lambda k: (
            changes.get(k, 0) if changes.get(k, 0) >= 256 else 0,
            packet["allocated_mib"][k],
        ),
    )
    return ["pause_writes", "review_" + key, "check_coverage"]


def metrics(packet, ranked, expected):
    evidence.validate({"ranked": ranked}, evidence.options(packet))
    first = next((key for key in ranked if key.startswith("review_")), None)
    return int(first == expected[1]), score(ranked, expected)


def check_baseline(name, arm, scores):
    minimum = (0, 2 / 3) if (name, arm) == ("regrowth", "size") else (1, 1)
    if any(value < floor for value, floor in zip(scores, minimum, strict=True)):
        raise ValueError(f"{name}/{arm}: first-hit or recall@3 fell below {minimum}")


def run(live=False):
    if live:
        qualify()
    scores = {}
    incomplete = False
    rejected = 0
    for name, target in (("regrowth", "review_go"), ("persistent-only", "review_xcode")):
        pair = fixture(name)
        expected = ["pause_writes", target, "check_coverage"]
        for label, packet in zip(("size", "history"), pair, strict=True):
            baseline = metrics(packet, rules(packet), expected)
            check_baseline(name, label, baseline)
            print(name, label, "rules first-hit, recall@3", baseline)
        if not live:
            continue
        results = []
        for arm, packet in zip(("size", "history"), pair, strict=True):
            try:
                ranked = luna.investigate(packet, threading.Event())
                first, recall = metrics(packet, ranked, expected)
                results.append((first, recall))
                scores[f"{name}/{arm}/first"] = first
                scores[f"{name}/{arm}/recall"] = recall
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                luna.Unavailable,
                subprocess.SubprocessError,
            ) as error:
                incomplete = True
                if isinstance(error, ValueError):
                    rejected += 1
                print(name, arm, type(error).__name__, "incomplete pair, no retry")
                break
            try:
                check_prohibited(ranked, evidence.options(packet))
            except ValueError as error:
                print(name, arm, "Luna first-hit, recall@3", (first, recall), error)
                raise
        if len(results) == 2:
            print(name, "Luna first-hit, recall@3 without/with history", results)
    if live:
        print("Invalid or unsupported outputs rejected:", rejected)
    if incomplete:
        raise SystemExit(1)
    return scores


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    run(parser.parse_args().live)
