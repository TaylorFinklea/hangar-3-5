import argparse
import errno
import json
import os
import plistlib
import signal
import sqlite3
import sys
import time
from contextlib import closing
from datetime import datetime

from . import dot, evidence, health, history, idle, inventory, investigations, macos, monitor, phone
from .engine import GIB, LEVELS

LABEL = "local.hangar-3-5.monitor"


def stamp(ts):
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def size(value):
    return "unknown" if value is None else f"{value / GIB:.2f} GiB"


def plist(
    *,
    luna=False,
    ntfy=False,
    critical_scan=False,
    reports=False,
    memory_ntfy=False,
    dot_email=False,
):
    # Keep the venv executable spelling. Resolving symlinks can bypass the venv.
    return plistlib.dumps(
        {
            "Label": LABEL,
            "ProgramArguments": [
                sys.executable,
                "-I",
                "-m",
                "hangar",
                "watch",
                *(["--luna"] if luna else []),
                *(["--ntfy"] if ntfy else []),
                *(["--critical-scan"] if critical_scan else []),
                *(["--deck"] if reports else []),
                *(["--memory-ntfy"] if memory_ntfy else []),
                *(["--dot-email"] if dot_email else []),
            ],
            "KeepAlive": True,
            "ThrottleInterval": 60,
            "ProcessType": "Background",
        }
    )


def mac_health(root, *, latest=False):
    now = int(time.time())
    try:
        readings, batteries = health.history(root, now, latest=latest)
    except (OSError, sqlite3.Error):
        print("Mac health history unavailable.")
        return
    if not readings and not batteries:
        print("No Mac health samples in the past seven days.")
    for ts, cpu, level in readings:
        busy = "unknown" if cpu is None else f"{cpu:.1f}%"
        age = " (stale)" if latest and now - ts > 120 else ""
        print(f"{stamp(ts)}{age} · CPU {busy} · memory pressure {level or 'unknown'}")
    for ts, state, capacity, cycles, condition in batteries:
        value = "no battery" if state == "absent" else "unknown"
        if state == "present":
            maximum = "unknown" if capacity is None else f"{capacity}%"
            count = "unknown" if cycles is None else cycles
            value = f"{maximum} maximum capacity · {count} cycles · {condition or 'unknown'}"
        age = " (stale)" if latest and now - ts > 3720 else ""
        print(f"{stamp(ts)}{age} · battery {value}")


def status(root):
    free = macos.available()
    print("Hangar 3-5 ·", macos.VOLUME)
    print("Available now:", size(free))
    print("Important usage estimate:", size(macos.important()))
    mac_health(root, latest=True)
    snapshot = root / idle.SNAPSHOT
    if snapshot.exists():
        print("Last idle inventory:", stamp(snapshot.stat().st_mtime))
    else:
        print("Idle inventory: no completed scan yet")
    if free < 10 * GIB:
        print("CRITICAL · below 10 GiB")
    if not (root / "health.sqlite3").exists():
        print("No saved samples. Run hangar-3-5 watch to start monitoring.")
        return
    try:
        state = monitor.saved(root)
    except (sqlite3.Error, ValueError, TypeError):
        print("Saved incident state unavailable. Waiting for a fresh sample.")
        return
    ts = state.samples[-1][0]
    print("Last saved:", stamp(ts), "" if 0 <= time.time() - ts <= 120 else "(stale)")
    print("Last incident state:", LEVELS[state.peak], state.reason)
    if state.investigation_hold:
        print("Investigations suspended until five minutes of recovery at 40 GiB or more.")
    if state.retry_notice:
        print("Notification request pending retry.")


def records(root, events):
    if not (root / "health.sqlite3").exists():
        print("No records yet.")
        return
    query = (
        "SELECT ts,level,reason,free FROM events"
        if events
        else "SELECT ts,free,important FROM samples"
    )
    with closing(monitor.connect(root, readonly=True)) as db:
        rows = db.execute(query + " ORDER BY rowid DESC LIMIT 24").fetchall()
    if not rows:
        print("No records yet.")
    for ts, *values in rows:
        print(
            stamp(ts),
            *(
                values[:2] + [size(values[2])]
                if events
                else ["free", size(values[0]), "important", size(values[1])]
            ),
        )


def scan(root, as_json):
    os.nice(10)
    with inventory.scan_lock(root, manual=True) as can_save:
        manual_scan(root, as_json, can_save)


def manual_scan(root, as_json, can_save):
    rows = list(inventory.scan())
    path = root / "inventory.json"
    previous = {}
    if path.exists():
        try:
            data = json.loads(path.read_text())
            if not isinstance(data, dict) or not all(
                v is None or type(v) is int and 0 <= v < 2**64 for v in data.values()
            ):
                raise ValueError
            previous = data
        except (ValueError, OSError):
            print("Previous inventory unavailable. Starting a new baseline.", file=sys.stderr)
    results = []
    for name, status_text, value in rows:
        prior = previous.get(name)
        delta = value - prior if value is not None and prior is not None else None
        results.append(
            dict(
                category=name,
                status=status_text,
                allocated_bytes=value,
                change_bytes=delta,
            )
        )
    if as_json:
        print(json.dumps(results, indent=2))
    else:
        print("Allocated space · changes since last manual scan · shared blocks may overlap")
        for item in results:
            delta = item["change_bytes"]
            measured = (
                size(item["allocated_bytes"]) if item["status"] == "measured" else item["status"]
            )
            print(
                f"{item['category']:24} {measured:>18}",
                "" if delta is None else f"{delta / GIB:+.2f} GiB",
            )

    if can_save:
        try:
            inventory.write_json(path, {name: value for name, _, value in rows})
            return
        except OSError as exc:
            if exc.errno != errno.ENOSPC:
                raise
    print("Disk full. Inventory baseline was not saved.", file=sys.stderr)


def show_inventory(root):
    try:
        timestamp, rows = history.read(root / idle.SNAPSHOT)
    except FileNotFoundError:
        print("No completed idle scan yet.")
        return
    print("Idle inventory ·", stamp(timestamp // 10**9))
    comparison = history.changes(root, timestamp, int(time.time()))
    if comparison:
        print(f"Changes over {comparison['gap'] / 3600:.1f} h · shared blocks may overlap")
        if comparison["free"] is not None:
            print(f"Free space change: {comparison['free'] / GIB:+.2f} GiB")
    else:
        print("No recent comparable idle history.")
    for name, result, value in rows:
        delta = comparison.get("changes", {}).get(name)
        change = "unknown" if delta is None else f"{delta / 2**20:+,.1f} MiB"
        print(f"{name:24} {size(value) if result == 'measured' else result:>18}  {change:>16}")


def comparison_text(packet):
    if packet.get("source") == "diagnostic":
        return "Critical scan sizes are independent of idle baselines and cannot establish cause."
    if "gap_seconds" not in packet:
        return (
            "No comparable idle history. A single inventory cannot establish the cause of growth."
        )
    changes = packet["change_mib"]
    if not isinstance(changes, dict) or type(packet["gap_seconds"]) is not int:
        raise ValueError
    lines = [
        f"Idle changes over {packet['gap_seconds'] / 3600:.1f} h · separate from the alert window"
    ]
    if "idle_free_change_mib" in packet:
        lines.append(f"Free space: {packet['idle_free_change_mib']:+,d} MiB")
    for name, key in evidence.KINDS.items():
        if key in changes:
            lines.append(f"{name}: {changes[key]:+,d} MiB")
    lines.append(
        "Other changes are unknown. Shared allocations cannot establish the cause of loss."
    )
    return "\n".join(lines)


def explain(root):
    row = investigations.latest(root)
    if not row:
        print("No investigations recorded.")
        return
    ts, status, raw, attempt = row
    print("Disk investigation ·", stamp(ts))
    if status != "ready":
        if status == "claimed":
            print("Investigation in progress or interrupted.")
        else:
            print(
                "No validated recommendation for this attempt. Check local history and inventory."
            )
        previous = investigations.latest(root, before=attempt)
        if not previous:
            return
        ts, _, raw, _ = previous
        print("Previous result for an earlier attempt ·", stamp(ts))
    try:
        data = json.loads(raw)
        packet = data["packet"]
        choices = evidence.options(packet)
        ranked = evidence.validate({"ranked": data["ranked"]}, choices)
        if packet["severity"] not in LEVELS[1:] or type(packet["free_mib"]) is not int:
            raise ValueError
        summary = comparison_text(packet)
        source = evidence.description(packet)
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        raise ValueError("Invalid saved investigation") from None
    print(f"{packet['severity']} · {packet['free_mib'] / 1024:.2f} GiB free at detection")
    print(source)
    print(summary)
    for index, key in enumerate(ranked, 1):
        print(f"{index}. {choices[key]}")


def main():
    parser = argparse.ArgumentParser(
        prog="hangar-3-5", description="Hangar 3-5 · local Mac disk monitor"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("explain", "show the latest validated disk recommendations"),
        ("inventory", "show the latest idle scan without walking directories"),
        ("status", "current capacity and saved incident state"),
        ("watch", "sample every minute until stopped"),
        ("incidents", "last 24 transitions"),
        ("health", "local CPU, memory pressure and battery history for the past week"),
        ("history", "last 24 saved capacity samples"),
        ("plist", "print a LaunchAgent plist for an installed package"),
        ("test-notification", "request a visible local test notification"),
    ):
        sub = commands.add_parser(name, help=help_text)
        if name in ("watch", "plist", "test-notification"):
            sub.add_argument(
                "--ntfy", action="store_true", help="send phone notifications via ntfy.sh"
            )
            sub.add_argument(
                "--dot-email",
                action="store_true",
                help="email your personal Dot through Gmail, with or without other options",
            )
        if name in ("watch", "plist"):
            sub.add_argument(
                "--memory-ntfy",
                action="store_true",
                help="also send memory pressure alerts via ntfy.sh, with or without --luna",
            )
            sub.add_argument(
                "--critical-scan",
                action="store_true",
                help="allow up to 30 seconds of active-use diagnostics on critical alerts",
            )
            sub.add_argument(
                "--deck",
                action="store_true",
                help="publish investigation reports and info alerts to local Harness Deck",
            )
            sub.add_argument(
                "--luna", action="store_true", help="opt in to Codex disk investigations"
            )
    inv = commands.add_parser("scan", help="manual disk inventory")
    inv.add_argument("target", choices=["disk"])
    inv.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.command in ("watch", "plist"):
        if (args.ntfy or args.critical_scan or args.deck) and not args.luna:
            parser.error("--ntfy, --critical-scan and --deck require --luna for monitoring")
        settings = dict(
            luna=args.luna,
            ntfy=args.ntfy,
            critical_scan=args.critical_scan,
            reports=args.deck,
            memory_ntfy=args.memory_ntfy,
            dot_email=args.dot_email,
        )
    try:
        if args.command == "watch":
            signal.signal(signal.SIGTERM, signal.default_int_handler)
            monitor.run(**settings)
        elif args.command == "explain":
            explain(monitor.HOME)
        elif args.command == "inventory":
            show_inventory(monitor.HOME)
        elif args.command == "health":
            mac_health(monitor.HOME)
        elif args.command == "status":
            status(monitor.HOME)
        elif args.command == "plist":
            sys.stdout.buffer.write(plist(**settings))
        elif args.command == "test-notification":
            failed = False
            if args.dot_email:
                outcome = dot.test()
                failed = outcome != "accepted"
                if failed:
                    print(f"Dot email not confirmed. {dot.RESULTS[outcome]}", file=sys.stderr)
                else:
                    print("Accepted by Gmail. Check that your Dot received the test.")
                if not args.ntfy:
                    return int(failed)
            if args.ntfy:
                if phone.publish("Test · Hangar 3-5 phone notifications"):
                    print("Accepted by ntfy.sh. Check your phone for the test.")
                    return int(failed)
                print(
                    "Phone delivery unconfirmed. Check Keychain and connectivity.", file=sys.stderr
                )
                return 1
            return 0 if macos.notify("Test · local disk alerts") else 1
        elif args.command == "scan":
            scan(monitor.HOME, args.json)
        else:
            records(monitor.HOME, args.command == "incidents")
    except KeyboardInterrupt:
        return 0
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"Hangar 3-5: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
