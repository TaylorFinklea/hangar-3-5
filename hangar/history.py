"""Two consecutive idle observations. The old snapshot remains rollback-readable."""

import json
import os
import stat

from . import inventory

SNAPSHOT = "idle-inventory.json"
HISTORY = "idle-history.json"
MAX_AGE = 12 * 3600
MAX_GAP = 24 * 3600
INVALID = (OSError, ValueError, KeyError, TypeError, RecursionError)


def read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Unsafe inventory")
        raw = stream.read(8193)
    if len(raw) > 8192:
        raise ValueError("Oversized inventory")
    return info.st_mtime_ns, json.loads(raw)


def observation(stamp, rows, free=None):
    if not isinstance(rows, list) or len(rows) > len(inventory.CATEGORIES):
        raise ValueError("Invalid inventory")
    sizes = {}
    seen = set()
    for row in rows:
        if not isinstance(row, (tuple, list)) or len(row) != 3:
            raise ValueError("Invalid row")
        name, status, value = row
        if name not in inventory.CATEGORIES or name in seen:
            raise ValueError("Unknown or duplicate category")
        seen.add(name)
        if status == "measured" and type(value) is int and 0 <= value < 2**63:
            sizes[name] = value
    return dict(stamp=stamp, sizes=sizes, free=free)


def records(root):
    stamp, rows = read(root / SNAPSHOT)
    current = observation(stamp, rows)
    try:
        _, doc = read(root / HISTORY)
    except FileNotFoundError:
        # A v1.2.1 snapshot uses the same whole-root du measurement.
        return current, None
    if doc["format"] != "du-skx-v1":
        raise ValueError("Incompatible inventory")
    latest = doc["latest"]
    if latest["stamp"] != stamp or latest["sizes"] != current["sizes"]:
        raise ValueError("Unpaired inventory")
    if latest["free"] is not None and (
        type(latest["free"]) is not int or not 0 <= latest["free"] < 2**63
    ):
        raise ValueError("Invalid free space")
    current["free"] = latest["free"]
    return current, doc["previous"]


def save(root, rows, free):
    try:
        previous, _ = records(root)
    except INVALID:
        previous = None
    path = root / SNAPSHOT
    current = observation(0, rows, free)
    inventory.write_json(path, rows)
    current["stamp"] = path.stat().st_mtime_ns
    inventory.write_json(
        root / HISTORY, dict(format="du-skx-v1", latest=current, previous=previous)
    )


def changes(root, stamp, now):
    try:
        current, previous = records(root)
        if not previous or current["stamp"] != stamp or type(previous["stamp"]) is not int:
            return {}
        age = now - stamp // 10**9
        gap_ns = stamp - previous["stamp"]
        if not 0 <= age <= MAX_AGE or not 0 < gap_ns <= MAX_GAP * 10**9:
            return {}
        old = previous["sizes"]
        if not isinstance(old, dict):
            return {}
        changes = {
            name: value - old[name]
            for name, value in current["sizes"].items()
            if type(old.get(name)) is int and 0 <= old[name] < 2**63
        }
        free = None
        if all(type(r["free"]) is int and 0 <= r["free"] < 2**63 for r in (current, previous)):
            free = current["free"] - previous["free"]
        return dict(gap=max(1, round(gap_ns / 10**9)), changes=changes, free=free)
    except INVALID:
        return {}
