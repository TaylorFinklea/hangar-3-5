"""One long-lived writer. A failed write never replaces live state with stale data."""

import fcntl
import json
import os
import sqlite3
import sys
import syslog
import time
from contextlib import closing
from dataclasses import asdict
from pathlib import Path

from . import dot, health, idle, investigations, macos, memory
from .engine import GIB, LEVELS, State

HOME = Path.home() / "Library/Application Support/Hangar 3-5"
HISTORY = 7 * 24 * 60
ERRORS = (sqlite3.Error, OSError)


def connect(root, *, readonly=False):
    path = root / "health.sqlite3"
    if readonly:
        return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
    return sqlite3.connect(path, timeout=1)


def saved(root):
    with closing(connect(root, readonly=True)) as db:
        row = db.execute("SELECT body FROM current WHERE id=1").fetchone()
        if row:
            return State.restore(json.loads(row[0]))
        raise ValueError("no saved sample")


def report(message):
    print(message, file=sys.stderr)
    syslog.syslog(syslog.LOG_WARNING, "Hangar 3-5: " + message)


class Monitor:
    def __init__(self, root, notify=macos.notify, investigator=None, mailer=None):
        self.mailer = mailer
        self.investigator = investigator
        self.root = root
        self.notify = notify
        self.state = State()
        self.pending = []
        self.degraded = False
        try:
            self.state = saved(root)
        except (*ERRORS, ValueError, TypeError, RecursionError):
            # Preserve alerts but avoid repeating a dispatch after loss of continuity.
            try:
                for name in ("health.sqlite3", investigations.DB):
                    try:
                        (root / name).lstat()
                    except FileNotFoundError:
                        continue
                    self.state.investigation_hold = True
            except OSError:
                self.state.investigation_hold = True

    def tick(self, now, free, estimate=macos.important):
        opening = not self.state.peak
        opened = self.state.opened  # Recovery clears it.
        event = self.state.observe(now, free)
        reason = self.state.reason or "above recovery threshold for 5 minutes"
        if event or self.state.retry_notice:
            label = LEVELS[self.state.peak] if self.state.peak else "resolved"
            message = f"{label.upper()} · {free / GIB:.2f} GiB free · {reason}"
            failed = self.notify(message) is False
            if failed and not self.state.retry_notice:
                report("Notification request failed. Retrying on the next sample.")
            self.state.retry_notice = failed
        if event:
            self.pending.append((now, event, reason, free))
            self.pending = self.pending[-100:]
        try:
            self.save(now, free, estimate())
        except ERRORS as exc:
            if not self.degraded:
                report(f"History unavailable: {exc}")
            self.degraded = True
        if event and self.mailer and not self.degraded and not self.state.investigation_hold:
            opened = self.state.opened if self.state.peak else opened
            self.mailer.disk(opened, event, reason, free, now)
        if (
            event
            and self.state.peak
            and self.investigator
            and not self.degraded
            and not self.state.investigation_hold
        ):
            self.investigator.submit(self.state, opening)
        return event

    def save(self, now, free, estimate):
        db = connect(self.root)
        try:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS current(id INTEGER PRIMARY KEY, body TEXT)")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS samples(ts INTEGER, free INTEGER, "
                    "important INTEGER)"
                )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS events(ts INTEGER, level TEXT, "
                    "reason TEXT, free INTEGER)"
                )
                db.execute(
                    "INSERT OR REPLACE INTO current VALUES (1,?)",
                    (json.dumps(asdict(self.state)),),
                )
                db.execute("INSERT INTO samples VALUES (?,?,?)", (now, free, estimate))
                db.executemany("INSERT INTO events VALUES (?,?,?,?)", self.pending)
                for table, limit in (("samples", HISTORY), ("events", 500)):
                    db.execute(
                        f"DELETE FROM {table} WHERE rowid <= (SELECT max(rowid) FROM {table}) - ?",
                        (limit,),
                    )
            self.pending.clear()
            self.degraded = False
        finally:
            db.close()


def run(
    root=HOME,
    *,
    luna=False,
    ntfy=False,
    critical_scan=False,
    reports=False,
    memory_ntfy=False,
    dot_email=False,
):
    os.umask(0o077)
    fd = fallback = None
    monitor = None
    investigator = None
    mailer = None
    if dot_email:
        try:
            mailer = dot.Mailer(root, report)
        except RuntimeError:
            report("Cannot start Dot email. Monitoring locally.")
    scheduler = idle.Scheduler()
    sampler = health.Sampler(memory.Alerts(ntfy=memory_ntfy, mailer=mailer))
    try:
        while True:
            started = time.monotonic()
            if fd is None:
                try:
                    root.mkdir(mode=0o700, parents=True, exist_ok=True)
                    fd = os.open(root, os.O_RDONLY)
                except OSError:
                    # Stay alive in memory even if the first mkdir hits ENOSPC.
                    if fallback is None:
                        # No new file required. Serialize cold starts of this installation.
                        fallback = os.open(__file__, os.O_RDONLY)
                        fcntl.flock(fallback, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if monitor is None:
                if luna:
                    try:
                        investigator = investigations.Investigator(
                            root,
                            report,
                            ntfy=ntfy,
                            critical_scan=critical_scan,
                            reports=reports,
                            mailer=mailer,
                        )
                    except (RuntimeError, OSError):
                        report("Cannot start investigator. Monitoring locally.")
                monitor = Monitor(root, investigator=investigator, mailer=mailer)
            try:
                monitor.tick(int(time.time()), macos.available())
                if not monitor.degraded and fd is not None:
                    scheduler.consider(root, report)
                    sampler.consider(root, report)
            except OSError as exc:
                report(f"Capacity unavailable: {exc}")
            time.sleep(max(1, 60 - (time.monotonic() - started)))
    finally:
        if investigator:
            investigator.close()
        if mailer:
            mailer.close()
        scheduler.close()
        if fallback is not None:
            os.close(fallback)
        if fd is not None:
            os.close(fd)
