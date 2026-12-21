"""Opt-in OTLP export. No imports or network activity in the watcher process."""

import argparse
import fcntl
import http.client
import json
import os
import plistlib
import re
import signal
import sqlite3
import ssl
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

from . import history, inventory, monitor

LABEL = "local.hangar-3-5.export"
APP_ID = "local.hangar-3-5.export.app"
APP_NAME = "Hangar 3-5 Export"
STATE = "export.json"
ROUTE = "/otlp/hangar/v1/metrics"
MAX_AGE = 4 * 3600
BATCH = 128
LEVELS = {"resolved": 0, "warning": 1, "high": 2, "critical": 3}
COLUMNS = {"samples": "free, important", "events": "level"}
COUNTERS = (
    "samples",
    "events",
    "expired",
    "lost",
    "invalid",
    "rejected",
    "resets",
    "failures",
    "retry",
    "partial",
    "last_accept",
)


def plist():
    app = Path.home() / "Applications" / f"{APP_NAME}.app"
    return plistlib.dumps(
        dict(
            Label=LABEL,
            StartInterval=60,
            RunAtLoad=True,
            ProcessType="Background",
            AssociatedBundleIdentifiers=[APP_ID],
            ProgramArguments=[str(app / "Contents/MacOS/HangarExport"), "--export"],
        )
    )


def host_name(value):
    if (
        not isinstance(value, str)
        or len(value) > 253
        or "." not in value
        or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in value.split(".")
        )
    ):
        raise ValueError("Expected a DNS name")
    return value


def identity(root):
    info = (root / "health.sqlite3").stat()
    return [info.st_dev, info.st_ino, int(getattr(info, "st_birthtime", 0) * 1e9)]


def snapshot(root, state):
    """Copy a bounded batch, releasing SQLite locks before encoding or I/O."""
    before = identity(root)
    rows = {}
    with closing(monitor.connect(root, readonly=True)) as db:
        db.execute("PRAGMA busy_timeout=50")
        db.execute("BEGIN")
        ends = {
            t: db.execute(f"SELECT coalesce(max(rowid),0) FROM {t}").fetchone()[0] for t in COLUMNS
        }
        if state.get("source") != before or any(state[t] > ends[t] for t in COLUMNS):
            if "source" in state:
                state["resets"] += 1
            state.update(ends, source=before)
        else:
            for t, columns in COLUMNS.items():
                rows[t] = db.execute(
                    f"SELECT rowid,ts,{columns} FROM {t} WHERE rowid>? ORDER BY rowid LIMIT ?",
                    (state[t], BATCH),
                ).fetchall()
    if identity(root) != before:
        raise OSError("History replaced during read")
    return rows


def capacity(value):
    return type(value) is int and 0 <= value < 2**63


def encode(rows, state, now, *, pending=None):
    series = {}

    def point(name, value, ts):
        series.setdefault(name, []).append(dict(timeUnixNano=str(ts * 10**9), asInt=str(value)))

    for table, batch in rows.items():
        prefix = True
        for rowid, ts, value, *extra in batch:
            gap = rowid - state[table] - 1
            if prefix and pending is not None:
                pending["lost"] += gap
                pending[table] = rowid - 1
            state["lost"] += gap
            state[table] = rowid
            if type(ts) is not int or ts > now or ts < state["started"]:
                skipped = "invalid"
            elif now - ts > MAX_AGE:
                skipped = "expired"
            elif table == "events" and value in LEVELS:
                point("hangar.disk.transition", LEVELS[value], ts)
                prefix = False
                continue
            elif table == "samples" and capacity(value):
                point("hangar.disk.free.bytes", value, ts)
                if capacity(extra[0]):
                    point("hangar.disk.important.bytes", extra[0], ts)
                prefix = False
                continue
            else:
                skipped = "invalid"
            state[skipped] += 1
            if prefix and pending is not None:
                pending[skipped] += 1
                pending[table] = rowid
    if not series:
        return None
    metrics = [dict(name=k, gauge=dict(dataPoints=v)) for k, v in series.items()]
    return json.dumps(
        {"resourceMetrics": [{"scopeMetrics": [{"metrics": metrics}]}]}, separators=(",", ":")
    ).encode()


def response(status, body):
    # A synchronous Collector may map a backend failure to HTTP 400.
    if status in (400, 429, 500, 502, 503, 504):
        return "retry"
    if status in (401, 403):
        return "auth"
    if status != 200:
        return "rejected"
    try:
        data = json.loads(body)
        if data == {}:
            return "accepted"
        if isinstance(data, dict) and set(data) == {"partialSuccess"}:
            partial = data["partialSuccess"]
            if isinstance(partial, dict) and set(partial) <= {"rejectedDataPoints", "errorMessage"}:
                if not isinstance(partial.get("errorMessage", ""), str):
                    return "rejected"
                count = partial.get("rejectedDataPoints", "0")
                if re.fullmatch(r"[0-9]{1,19}", str(count)) and int(count) < 2**63:
                    return "partial" if int(count) > 0 else "accepted"
    except (ValueError, RecursionError):
        pass
    return "rejected"


def send(host, payload):
    try:
        result = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", LABEL, "-a", host, "-w"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=3,
            check=True,
        )
        token = result.stdout.removesuffix(b"\n")
        if not re.fullmatch(rb"[A-Za-z0-9._~+/-]{1,2048}={0,2}", token):
            return "auth"
    except (OSError, subprocess.SubprocessError):
        return "auth"
    try:
        with closing(
            http.client.HTTPSConnection(host, timeout=6, context=ssl.create_default_context())
        ) as conn:
            conn.request(
                "POST",
                ROUTE,
                body=payload,
                headers={"Content-Type": "application/json", "Authorization": b"Bearer " + token},
            )
            reply = conn.getresponse()
            if reply.status != 200:
                return response(reply.status, b"")
            if reply.headers.get_content_type() != "application/json":
                return "rejected"
            body = reply.read(65537)
            return response(reply.status, body) if len(body) <= 65536 else "rejected"
    except ssl.SSLCertVerificationError:
        return "certificate"
    except (OSError, http.client.HTTPException):
        return "retry"


def load(root):
    _, state = history.read(root / STATE)
    host_name(state["host"])
    if (
        state.get("result")
        not in (
            "initialized",
            "accepted",
            "auth",
            "certificate",
            "partial",
            "gap",
            "retry",
            "rejected",
        )
        or not all(type(state[k]) is int and state[k] >= 0 for k in (*COUNTERS, "started"))
        or not isinstance(state["source"], list)
        or len(state["source"]) != 3
        or not all(type(v) is int for v in state["source"])
    ):
        raise ValueError("Invalid export state")
    return state


def once(root, now=None, *, initialize=None, expected_host=None):
    clock = time.time if now is None else lambda: now
    started = int(clock())
    with (root / "export.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = root / STATE
        if initialize is not None:
            if os.path.lexists(path):
                raise ValueError("Already initialized")
            state: dict[str, int | str] = dict.fromkeys(COUNTERS, 0)
            state.update(host=host_name(initialize), started=started, result="initialized")
            snapshot(root, state)
            inventory.write_json(path, state)
            return "initialized"
        state = load(root)
        if expected_host is not None and state["host"] != expected_host:
            raise ValueError("Export destination differs from signed app")
        if started < state["retry"] <= started + 900:
            return "backoff"
        proposed = state.copy()
        rows = snapshot(root, proposed)
        checked = int(clock())
        payload = encode(rows, proposed, checked, pending=state)
        if payload is None:
            if proposed != state or any(rows.values()):
                proposed.update(result="gap", failures=0, retry=0)
                inventory.write_json(path, proposed)
            return "idle"
        outcome = send(state["host"], payload)
        if outcome in ("retry", "auth", "certificate"):
            state["failures"] += 1
            state["retry"] = checked + min(900, 60 * 2 ** min(state["failures"] - 1, 4))
        else:
            state = proposed
            state.update(failures=0, retry=0)
            if outcome == "accepted":
                state["last_accept"] = checked
            else:
                state[outcome] += 1
        state["result"] = outcome
        inventory.write_json(path, state)
        return outcome


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("init", "once", "status", "plist"))
    action = parser.parse_args().action
    os.umask(0o077)
    if action == "plist":
        sys.stdout.buffer.write(plist())
        return 0
    try:
        if action == "status":
            state = load(monitor.HOME)
            print(json.dumps({k: state[k] for k in (*COUNTERS, "result")}))
            return 0
        host = input("Gateway DNS name: ").strip().lower() if action == "init" else None
        signal.alarm(25)
        try:
            result = once(monitor.HOME, initialize=host)
        finally:
            signal.alarm(0)
        print("Export", result)
        return 0 if result in ("initialized", "accepted", "idle", "backoff") else 1
    except (EOFError, OSError, sqlite3.Error, ValueError, KeyError, TypeError, RecursionError):
        print(
            "Export unavailable. Check local history, settings and delivery state.", file=sys.stderr
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
