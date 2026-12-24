"""A closed vocabulary for both sides of the investigation boundary."""

import json
import time

from . import history, inventory, macos
from .engine import GIB, LEVELS

# Only these identifiers, never strings from the snapshot, reach the model.
KINDS = {
    "Xcode builds": "xcode",
    "Simulator devices": "simulators",
    "Swift packages": "swift",
    "Go builds": "go",
    "Homebrew": "homebrew",
    "npm": "npm",
    "npx": "npx",
    "pnpm": "pnpm",
    "uv": "uv",
    "Cargo registry": "cargo",
    "Docker VM": "docker",
    "Ollama models": "ollama",
    "Hugging Face models": "huggingface",
}
SPECIAL = {"simulators", "docker", "ollama", "huggingface"}
TRIGGERS = {
    "below 10 GiB": "critical",
    "below 20 GiB for 5 minutes": "high",
    "below 35 GiB for 15 minutes": "low",
    "lost over 15 GiB in an hour": "rapid",
}


def measurements(root, now):
    try:
        stamp, rows = history.read(root / history.SNAPSHOT)
        age = now - stamp // 10**9
        if not 0 <= age <= history.MAX_AGE:
            return None, {}, {}
        sizes = history.observation(stamp, rows)["sizes"]
        return (
            age // 60,
            {KINDS[k]: v // 2**20 for k, v in sizes.items()},
            history.changes(root, stamp, now),
        )
    except history.INVALID:
        return None, {}, {}


def signed_mib(value):
    return (1 if value >= 0 else -1) * (abs(value) // 2**20)


def diagnostic(root, stop):
    """An investigation-only walk. Never write an inventory or wait for a scan."""

    def eligible():
        return not stop.is_set() and macos.available() >= GIB

    try:
        with inventory.scan_lock(root):
            if not eligible():
                raise inventory.Interrupted
            rows = list(inventory.scan(budget=30, guard=eligible))
            if not eligible():
                raise inventory.Interrupted
            sizes = history.observation(0, rows)["sizes"]
            if sizes:
                return {KINDS[k]: v // 2**20 for k, v in sizes.items()}, int(time.time())
    except inventory.Interrupted:
        raise
    except (OSError, ValueError):
        pass
    return None


def build(root, state, *, diagnostic_stop=None):
    now, free = state.samples[-1]
    start, initial = state.samples[0]
    fresh = diagnostic(root, diagnostic_stop) if diagnostic_stop is not None else None
    if fresh:
        sizes, completed = fresh
        age, changes = None, {}
    else:
        age, sizes, changes = measurements(root, now)
    packet = {
        "version": 2,
        "source": "diagnostic"
        if fresh
        else ("idle_fallback" if diagnostic_stop is not None else "idle"),
        "severity": LEVELS[state.peak],
        "trigger": TRIGGERS[state.reason],
        "free_mib": free // 2**20,
        "window_seconds": now - start,
        "large_loss": initial - free > 15 * 1024**3,
        "net_loss_mib": (initial - free) // 2**20,
        "inventory_age_minutes": age,
        "allocated_mib": sizes,
        "unknown": sorted(set(KINDS.values()) - sizes.keys()),
    }

    if fresh:
        packet["measurement_delay_seconds"] = max(0, completed - now)
    if changes:
        packet["change_mib"] = {KINDS[k]: signed_mib(v) for k, v in changes["changes"].items()}
        packet["gap_seconds"] = changes["gap"]
        if changes["free"] is not None:
            packet["idle_free_change_mib"] = signed_mib(changes["free"])
    return packet


def description(packet):
    source = packet.get("source", "idle")
    if source == "diagnostic":
        delay = packet["measurement_delay_seconds"]
        if type(delay) is not int or delay < 0:
            raise ValueError("Invalid measurement delay")
        return f"Critical scan completed {delay} s after detection"
    age = packet["inventory_age_minutes"]
    if age is not None and type(age) is not int:
        raise ValueError("Invalid inventory age")
    prefix = "Critical scan unavailable. " if source == "idle_fallback" else ""
    return prefix + (
        "No recent inventory" if age is None else f"Idle inventory was {age} min old at detection"
    )


def growth_note(packet, keys):
    changes = packet.get("change_mib", {})
    for action in keys:
        if not action.startswith("review_"):
            continue
        key = action.removeprefix("review_")
        if changes.get(key, 0) < 256:
            return ""
        name = next(name for name, k in KINDS.items() if k == key)
        return (
            f"{name} grew {changes[key]:,} MiB over {packet['gap_seconds'] / 3600:.1f} h "
            f"ending {packet['inventory_age_minutes']} min before detection. "
        )
    return ""


def options(packet):
    """Deterministic fallback ranking and the only permitted next steps."""
    choices = {}
    if packet["free_mib"] < 10 * 1024 or packet["large_loss"]:
        choices["pause_writes"] = "Pause optional large downloads or builds and recheck free space."
    if packet["unknown"]:
        choices["check_coverage"] = "Review missing measurements with a manual disk scan when idle."
    sizes = packet["allocated_mib"]
    for name, key in sorted(KINDS.items(), key=lambda pair: -sizes.get(pair[1], 0)):
        if sizes.get(key, 0) < 1024:
            continue
        caution = (
            "Preserve data until reviewed." if key in SPECIAL else "Check for active builds first."
        )
        choices["review_" + key] = (
            f"Inspect {name} ({sizes[key] / 1024:.1f} GiB allocated). {caution}"
        )
    choices["compare_history"] = "Compare free space with recent samples using hangar-3-5 history."
    return choices


# Rejection reasons. The class name is the diagnostic, so it must never carry model output.
class InvalidResponseShape(ValueError):
    pass


class RankedNotList(ValueError):
    pass


class InvalidRankedCount(ValueError):
    pass


class NonStringAction(ValueError):
    pass


class UnsupportedAction(ValueError):
    pass


class DuplicateAction(ValueError):
    pass


class PauseWritesNotFirst(ValueError):
    pass


def validate(answer, choices):
    if not isinstance(answer, dict) or set(answer) != {"ranked"}:
        raise InvalidResponseShape("Invalid response")
    ranked = answer["ranked"]
    if not isinstance(ranked, list):
        raise RankedNotList("Unsupported recommendation")
    if not 1 <= len(ranked) <= 3:
        raise InvalidRankedCount("Unsupported recommendation")
    if any(type(key) is not str for key in ranked):
        raise NonStringAction("Unsupported recommendation")
    if any(key not in choices for key in ranked):
        raise UnsupportedAction("Unsupported recommendation")
    if len(set(ranked)) != len(ranked):
        raise DuplicateAction("Unsupported recommendation")
    if "pause_writes" in choices and ranked[0] != "pause_writes":
        raise PauseWritesNotFirst("Unsupported recommendation")
    return ranked


def request(packet):
    allowed = list(options(packet))
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["ranked"],
        "properties": {"ranked": {"type": "array", "items": {"type": "string", "enum": allowed}}},
    }
    prompt = """Dispatched investigator: task disk (tier: Light, lane: triage)
Use only the following numeric disk evidence. No tools, files, commands, changes or delegation.
Return JSON only, with up to three distinct permitted IDs in ranked, highest priority first.
The order of the evidence and of the permitted IDs does not indicate priority.
Each review_X ID refers to X in the evidence, and a review is eligible only if its ID is permitted.
Rebuildable caches are xcode, swift, go, homebrew, npm, npx, pnpm, uv and cargo.
Persistent data is simulators, docker, ollama and huggingface. If any cache review is permitted,
persistent reviews are ineligible regardless of size.
Rank cache reviews with change_mib of at least 256 first, in descending change_mib, breaking ties
by descending allocated_mib. Growth in change_mib was measured over gap_seconds.
Rank the remaining cache reviews in descending allocated_mib. If no cache has a qualifying
change_mib, rank all cache reviews in descending allocated_mib.
If only persistent reviews are permitted, rank them in descending allocated_mib alone.
Put pause_writes first when permitted. Reserve one slot for check_coverage when permitted.
Fill the other slots with the highest-ranked eligible reviews, placed before check_coverage.
Use compare_history only if a slot is still empty.
Diagnostic sizes were measured after detection. Idle and fallback sizes are older.
Do not assume an older cache caused the incident. Missing or partial sizes are unknown.
Missing changes are unknown. Changes cannot establish cause or reclaimable space.
No further checks. Evidence and permitted IDs follow.
"""
    return prompt + json.dumps([packet, allowed], separators=(",", ":")), schema
