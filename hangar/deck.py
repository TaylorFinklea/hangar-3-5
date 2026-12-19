"""Quiet local investigation reports with one informational note thread per incident."""

import json
import os
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from . import evidence
from .engine import LEVELS

PROJECT = "hangar-3-5"


def manifest(opened, phase, detected, packet, result):
    if phase not in ("opening", "critical") or type(opened) is not int or opened < 0:
        raise ValueError("Invalid incident")
    if (
        type(detected) is not int
        or packet["severity"] not in LEVELS[1:]
        or packet["version"] != 2
        or packet["source"] not in ("diagnostic", "idle", "idle_fallback")
    ):
        raise ValueError("Invalid detection")
    sizes = packet["allocated_mib"]
    free = packet["free_mib"]
    if (
        not isinstance(sizes, dict)
        or not sizes.keys() <= set(evidence.KINDS.values())
        or any(type(n) is not int or not 0 <= n < 2**44 for n in [free, *sizes.values()])
    ):
        raise ValueError("Invalid sizes")
    title = f"Disk investigation · {packet['severity']} · {free / 1024:.2f} GiB free at detection"
    loss = packet["net_loss_mib"]
    window = packet["window_seconds"]
    if type(window) is not int or type(loss) is not int:
        raise ValueError("Invalid window")
    detail = f"Free space changed by {-loss:+,} MiB over {window} seconds before detection."
    if window == 0:
        detail = "No earlier continuous sample was available."
    detail += f" {evidence.description(packet)}."
    detail += f" {len(sizes)} of {len(evidence.KINDS)} categories measured."
    changes = packet.get("change_mib", {})
    columns = ["Category", "Allocated"]
    if changes:
        gap = packet["gap_seconds"]
        if (
            type(gap) is not int
            or not 0 < gap <= 86400
            or packet["source"] == "diagnostic"
            or not isinstance(changes, dict)
            or not changes.keys() <= sizes.keys()
            or any(type(n) is not int for n in changes.values())
        ):
            raise ValueError("Invalid changes")
        columns.append(f"Change over {gap / 3600:.1f} h between idle scans")
    rows = []
    for name, key in evidence.KINDS.items():
        row = [name, f"{sizes[key] / 1024:.2f} GiB" if key in sizes else "Unknown"]
        if changes:
            row.append(f"{changes[key]:+,} MiB" if key in changes else "Unknown")
        rows.append(row)
    blocks = [dict(type="prose", title="At detection", markdown=detail)]
    if result:
        choices = evidence.options(packet)
        keys = evidence.validate({"ranked": result["ranked"]}, choices)
        blocks.append(
            dict(
                type="recommendations",
                title="Luna’s recommendations",
                items=[dict(id=k, markdown=choices[k]) for k in keys],
            )
        )
    else:
        blocks.append(
            dict(
                type="prose",
                title="Luna unavailable",
                markdown="No validated recommendations were returned.",
            )
        )
    blocks.extend(
        [
            dict(type="table", title="Storage evidence", columns=columns, rows=rows),
            dict(
                type="prose",
                title="Limits and follow-up",
                markdown=(
                    "Allocated sizes can overlap. They cannot establish what caused a loss or "
                    "how much space can be recovered. Leave a note on this incident in the "
                    "Hangar 3-5 Inbox for the next lead session. Notes never start cleanup."
                ),
            ),
        ]
    )
    return dict(
        schema="harness-deck/report@1",
        id=f"disk-{opened}-{phase}",
        project=PROJECT,
        harness="codex",
        agent="gpt-6-luna",
        kind="investigation",
        title=title,
        created=datetime.fromtimestamp(detected, UTC).isoformat(),
        status="done",
        blocks=blocks,
    )


def command(*args):
    executable = next(
        p for p in ("/opt/homebrew/bin/hdeck", "/usr/local/bin/hdeck") if os.access(p, os.X_OK)
    )
    subprocess.run(
        [executable, *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=4,
        check=True,
    )


def publish(opened, phase, detected, packet, result):
    report = manifest(opened, phase, detected, packet, result)
    directory = Path.home()
    for part in (".harness", "reports", PROJECT, report["id"]):
        directory /= part
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink() or directory.stat().st_uid != os.getuid():
            raise ValueError("Unsafe report destination")
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        # Deck indexes every report.json recursively, including interrupted writes.
        path = Path(tmp) / "pending.json"
        path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        path.chmod(0o600)
        command("validate", str(path))
        try:
            # Atomic create, never replace a report or touch existing responses.
            os.link(path, directory / "report.json")
        except FileExistsError:
            return
    command(
        "alert",
        "raise",
        "--severity",
        "info",
        "--project",
        PROJECT,
        "--source",
        PROJECT,
        "--key",
        f"disk-{opened}",
        "--title",
        report["title"],
        "--link",
        f"/r/{PROJECT}/{report['id']}",
        "--detail",
        f"Reports → {PROJECT} · {datetime.fromtimestamp(detected).astimezone():%Y-%m-%d %H:%M %Z}. "
        "Leave a note for the next Hangar lead session. "
        "Notes do not run commands or start cleanup.",
    )
