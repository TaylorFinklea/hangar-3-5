"""Memory pressure alerts. Messages use fixed text and never identify a process."""

import ctypes as c
import os
import secrets
import sqlite3
import time
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass

from . import health, macos, phone
from .engine import GIB

# Minutes 15, 45, 105 and 225 after the first notice, then every two hours.
INTERVALS = (900, 1800, 3600, 7200)
ATTEMPTS = 3
JITTER = 2  # Samples about a minute apart can measure slightly under 60 seconds.
MAX_PIDS = 4096
GENERIC = "Save your work, then quit apps you are not using."
ADVICE = {
    "Browsers and web content": "Close tabs and windows you do not need.",
    "Developer tools": "Stop builds and simulators you do not need.",
    "Virtual machines and containers": "Shut down virtual machines or containers you do not need.",
    "Local AI models": "Unload models you are not using.",
    "Chat and meeting apps": "Quit chat or meeting apps you are not using.",
}
BROWSERS, DEVELOPER, VIRTUAL, MODELS, CHAT = ADVICE
CATEGORIES = {
    "Safari.app": BROWSERS,
    "Google Chrome.app": BROWSERS,
    "Firefox.app": BROWSERS,
    "Microsoft Edge.app": BROWSERS,
    "Brave Browser.app": BROWSERS,
    "Arc.app": BROWSERS,
    "com.apple.WebKit.WebContent.xpc": BROWSERS,
    "com.apple.WebKit.GPU.xpc": BROWSERS,
    "Xcode.app": DEVELOPER,
    "Simulator.app": DEVELOPER,
    "Visual Studio Code.app": DEVELOPER,
    "Cursor.app": DEVELOPER,
    "Android Studio.app": DEVELOPER,
    "Docker.app": VIRTUAL,
    "OrbStack.app": VIRTUAL,
    "UTM.app": VIRTUAL,
    "Parallels Desktop.app": VIRTUAL,
    "VMware Fusion.app": VIRTUAL,
    "com.apple.Virtualization.VirtualMachine.xpc": VIRTUAL,
    "Ollama.app": MODELS,
    "LM Studio.app": MODELS,
    "Slack.app": CHAT,
    "Discord.app": CHAT,
    "Microsoft Teams.app": CHAT,
    "zoom.us.app": CHAT,
}


def processes(deadline):
    """Yield (executable path, physical footprint) for processes this user can measure."""
    lib = c.CDLL("/usr/lib/libSystem.B.dylib")
    pids = (c.c_int * MAX_PIDS)()
    count = lib.proc_listallpids(pids, c.sizeof(pids))
    if not 0 < count < MAX_PIDS:
        raise OSError("process list unavailable")
    # sys/resource.h rusage_info_v0: a 16-byte UUID, then ten 64-bit counters.
    usage = (c.c_uint64 * 12)()
    path = c.create_string_buffer(4096)
    for pid in pids[:count]:
        if time.monotonic() > deadline:
            raise TimeoutError
        if lib.proc_pid_rusage(pid, 0, usage):
            continue  # Another user's process, or one that just exited.
        length = lib.proc_pidpath(pid, path, len(path))
        yield os.fsdecode(path.raw[: max(0, length)]), usage[9]


def group(path):
    # The outermost bundle owns its helpers.
    for part in path.split("/"):
        if part.endswith((".app", ".xpc")):
            return CATEGORIES.get(part, part)
    return path


def contributor(read=processes):
    """Name a category only if it clearly leads. Paths stay in memory and are discarded."""
    try:
        totals = Counter()
        deadline = time.monotonic() + 1
        for path, size in read(deadline):
            totals[group(path)] += size
        if time.monotonic() > deadline:
            return None  # The last lookup finished late.
        (name, size), (_, runner_up) = (totals.most_common(2) + [("", 0)] * 2)[:2]
    except Exception:
        return None
    return name if name in ADVICE and size >= 2 * GIB and size >= 1.5 * runner_up else None


def text(severity, category=None, *, reminder=False):
    state = "still under pressure" if reminder else "under pressure"
    lead = f"{category} lead the usage Hangar could measure. " if category else ""
    return (
        f"{severity.upper()} · Memory {state}. {lead}{ADVICE.get(category, GENERIC)} "
        "Check Memory in Activity Monitor."
    )


@dataclass
class Incident:
    severity: str
    step: int
    noticed: int
    # Names the incident in email. Random, because a clock change can repeat a time.
    opened: int | None = None  # None if it was not recorded.


@dataclass
class Notice:
    severity: str
    message: str
    channels: list[Callable]
    attempts: int = 0
    wait: int = 0


def load(root):
    path = root / health.DB
    if not path.exists() or not path.stat().st_size:
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        # Older versions lack one or both tables.
        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_master")}
        if "memory_incident" not in tables:
            return None
        row = db.execute("SELECT severity,step,noticed FROM memory_incident").fetchone()
        identity = (
            db.execute("SELECT opened,noticed FROM memory_identity").fetchone()
            if "memory_identity" in tables
            else None
        )
    if row is None:
        return None
    severity, step, noticed = row
    if (
        severity not in ("warning", "critical")
        or type(step) is not int
        or not 0 <= step < len(INTERVALS)
        or type(noticed) is not int
        or not 0 <= noticed < 2**35
    ):
        raise ValueError("invalid memory incident")
    opened, matched = identity or (None, None)
    if matched != noticed or type(opened) is not int or not 0 <= opened < 2**63:
        # An older version moved on without updating it. This only affects email.
        opened = None
    return Incident(severity, step, noticed, opened)


def save(root, incident):
    with closing(sqlite3.connect(root / health.DB, timeout=1)) as db, db:
        health.prepare(db)
        db.execute("DELETE FROM memory_incident")
        db.execute("DELETE FROM memory_identity")
        if incident:
            db.execute(
                "INSERT INTO memory_incident VALUES (1,?,?,?)",
                (incident.severity, incident.step, incident.noticed),
            )
            db.execute(
                "INSERT INTO memory_identity VALUES (1,?,?)", (incident.opened, incident.noticed)
            )


class Alerts:
    """One incident until five normal minutes. Timers live in memory, suppression on disk."""

    def __init__(
        self,
        *,
        ntfy=False,
        notify=macos.notify,
        publish=phone.publish,
        inspect=None,
        mailer=None,
    ):
        self.mailer = mailer
        self.ntfy = ntfy
        self.notify = notify
        self.publish = publish
        self.inspect = inspect or contributor
        self.previous = self.incident = self.pending = None
        self.recovered = None  # Incident and recovery time until saved and emailed.
        self.since = {}
        self.escalates = ()  # Saved severities that a local critical notice escalated.
        self.loaded = self.dirty = self.degraded = self.failed = self.relieved = False

    def observe(self, root, now, awake, level, report):
        """Take one reading. now is wall time and awake is uptime without sleep."""
        try:
            self.advance(root, now, awake, level, report)
            self.failed = False
        except Exception:
            # Never put sensor, storage or child process details in the system log.
            self.pending = None
            self.since.clear()
            if not self.failed:
                report("Memory alert check failed. Trying again on the next sample.")
            self.failed = True

    def sync(self, root, report):
        """Merge saved suppression once, then write newer state that has not reached disk."""
        try:
            if not self.loaded:
                try:
                    self.merge(load(root))
                except ValueError:
                    # Invalid state stays untrusted until newer state replaces it.
                    if not self.dirty:
                        raise
                self.loaded = True
            if self.dirty:
                save(root, self.incident)
            self.dirty = self.degraded = False
        except (sqlite3.Error, OSError, ValueError):
            if not self.degraded:
                report("Memory alert state unavailable. Alerting on this Mac only.")
            self.degraded = True

    def merge(self, saved):
        """Combine saved state with an incident opened while it could not be read."""
        local = self.incident
        escalated = saved and saved.severity in self.escalates
        if saved and self.relieved:
            saved.severity = "warning"
        if saved and local and saved.opened is not None:
            local.opened = saved.opened
        if not (saved and local):
            self.incident = local or saved
        elif not escalated:
            # Only an escalation restarts backoff. Otherwise keep the longer wait.
            local.severity = saved.severity
            local.step = max(local.step, saved.step)
            local.noticed = max(local.noticed, saved.noticed)

    def store(self, root, report):
        self.dirty = True
        self.sync(root, report)

    def held(self, name, now, seconds):
        return name in self.since and now - self.since[name] >= seconds - JITTER

    def advance(self, root, now, awake, level, report):
        previous, self.previous = self.previous, (now, awake)
        elapsed, active = (now - previous[0], awake - previous[1]) if previous else (0, 0)
        if level is None or not 0 < elapsed <= 120 or abs(elapsed - active) > 1:
            # Unknown, restart, sleep or a clock jump. Keep the incident, start timing again.
            self.since.clear()
            self.pending = None
        if level is None:
            self.previous = None
            return
        if level != "normal":
            self.recovered = None  # Even brief pressure makes an unsent recovery stale.
        for name, current in (
            ("normal", level == "normal"),
            ("elevated", level != "normal"),
            ("warning", level == "warning"),
            ("critical", level == "critical"),
        ):
            if current:
                self.since.setdefault(name, now)
            else:
                self.since.pop(name, None)

        if self.dirty or not self.loaded:
            self.sync(root, report)
        # State that could not be read cannot rule out a recent phone notice.
        trusted = self.loaded
        severity = None
        if self.held("critical", now, 60):
            severity = "critical"
        elif self.held("elevated", now, 300):
            severity = "warning"
        if self.pending and self.pending.severity != severity:
            self.pending = None

        incident = self.incident
        if self.held("normal", now, 300):
            if incident or not self.loaded:
                # Recovery also replaces saved state that could not be read.
                self.incident = None
                self.loaded = True
                if incident and incident.opened is not None:
                    self.recovered = incident.opened, now
                self.store(root, report)
            if self.mailer and self.recovered is not None and not self.dirty:
                # Unsaved recovery could reopen the old incident after a restart.
                opened, at = self.recovered
                self.mailer.memory(opened, "resolved", at)
                self.recovered = None
            if incident:
                self.notify("RESOLVED · Memory pressure normal for 5 minutes.")
            return
        if incident and incident.noticed > now:
            # A backward clock change must not extend the wait beyond one interval.
            incident.noticed = int(now)
            self.store(root, report)
        if self.held("warning", now, 300):
            self.relieved = True  # Also applies to saved state that is read later.
            if incident and incident.severity == "critical":
                incident.severity = "warning"  # Sustained relief lets critical alert again.
                self.store(root, report)

        if severity:
            fresh = not incident or (severity, incident.severity) == ("critical", "warning")
            opened = incident.opened if incident else None
            if opened is None:
                opened = secrets.randbits(63)
            if fresh:
                self.incident = Incident(severity, 0, int(now), opened)
                if severity == "critical":
                    # Saved critical needs sustained relief first. Later relief keeps the reset.
                    self.escalates = ("warning", "critical") if self.relieved else ("warning",)
            elif incident and now - incident.noticed >= INTERVALS[incident.step]:
                incident.step = min(incident.step + 1, len(INTERVALS) - 1)
                incident.noticed = int(now)
                incident.opened = opened
            else:
                self.deliver(report)
                return
            # Reserve before delivery. A crash can lose this notice but cannot repeat it.
            self.store(root, report)
            channels = [self.notify]
            if self.ntfy and trusted and not self.dirty:
                channels.append(self.publish)
            category = self.inspect() if fresh else None
            if self.mailer and trusted and not self.dirty:
                self.mailer.memory(opened, severity, now, category, reminder=not fresh)
            self.pending = Notice(severity, text(severity, category, reminder=not fresh), channels)
            self.deliver(report)

    def deliver(self, report):
        notice = self.pending
        if not notice:
            return
        if notice.wait:
            notice.wait -= 1
            return
        notice.wait = notice.attempts  # Retry on the next sample, then two samples later.
        notice.attempts += 1
        notice.channels = [send for send in notice.channels if send(notice.message) is False]
        if notice.channels and notice.attempts == 1:
            report("Memory notification unconfirmed. Retrying while pressure continues.")
        if not notice.channels or notice.attempts >= ATTEMPTS:
            self.pending = None
