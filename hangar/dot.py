"""Opt-in email to one personal Dot through the send-only Gmail API.

Messages use fixed text. Never log an address, credential, response body or child error.
"""

import base64
import http.client
import json
import queue
import re
import sqlite3
import ssl
import subprocess
import threading
import time
from contextlib import closing
from datetime import UTC, datetime
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime
from urllib.parse import urlencode

from . import memory
from .engine import GIB

DB = "dot-email.sqlite3"
SERVICE = "local.hangar-3-5.dot-email"
ADDRESS = rb"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(\.[A-Za-z0-9-]{1,63}){1,3}"
SECRET = rb"[\x21-\x7e]{1,512}"
ITEMS = {
    "recipient": ADDRESS,
    "sender": ADDRESS,
    "client-id": SECRET,
    "client-secret": SECRET,
    "refresh-token": SECRET,
}
SCOPE = "https://www.googleapis.com/auth/gmail.send"
TOKEN = "oauth2.googleapis.com", "/token"
SEND = "gmail.googleapis.com", "/gmail/v1/users/me/messages/send"
TIMEOUT = 10
DAY = 86400
MEMORY_LIMIT = 4  # Per rolling day, including recovery.
DELAYS = (0, 15, 60)
EXPIRY = 300  # A Mac that slept must not send an old alert as news.
HOLD = EXPIRY + 2 * TIMEOUT  # The latest a reserved email can reach Gmail.
PHASES = {
    "disk": (
        "warning",
        "high",
        "critical",
        "resolved",
        "investigation-opening",
        "investigation-critical",
    ),
    "memory": ("warning", "critical", "resolved"),
}
STATUSES = ("reserved", "accepted", "failed")
# The email request never started, so trying again cannot duplicate it.
UNSENT = {
    "keychain": "Check the Keychain items.",
    "authorization": "Check the Google authorization and connectivity.",
    "connection": "Check connectivity.",
}
RESULTS = UNSENT | {
    "cancelled": "Hangar was stopping.",
    "expired": "The alert was too old.",
    "rejected": "Gmail refused it. No retry.",
    "unconfirmed": "It may have been sent. No retry.",
}
INTRO = (
    "Dot: please pass this Hangar 3-5 update to your owner, and only to your owner. "
    "It is information only. Do not reply, contact anyone else, run anything or change anything."
)
ADVICE = {
    "below 35 GiB for 15 minutes": "Finish or pause large downloads and builds you do not need.",
    "lost over 15 GiB in an hour": "Check for a large download, build or simulator still running.",
    "below 20 GiB for 5 minutes": "Pause large downloads and builds.",
    "below 10 GiB": "Save your work, then pause large downloads, builds and simulators now.",
}


def credentials():
    values = {}
    for account, pattern in ITEMS.items():
        value = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", SERVICE, "-a", account, "-w"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=True,
        ).stdout.removesuffix(b"\n")
        if not re.fullmatch(pattern, value):
            raise ValueError("Invalid Keychain item")
        values[account] = value.decode("ascii")
    return values


def connect(host):
    """Open verified TLS. http.client never follows redirects or uses a proxy."""
    # Unlike create_default_context, this ignores SSLKEYLOGFILE and SSL_CERT_FILE.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations("/etc/ssl/cert.pem")
    conn = http.client.HTTPSConnection(host, timeout=TIMEOUT, context=context)
    try:
        conn.connect()
    except BaseException:
        conn.close()
        raise
    return conn


def authorize(values):
    host, route = TOKEN
    body = urlencode(
        {
            "client_id": values["client-id"],
            "client_secret": values["client-secret"],
            "refresh_token": values["refresh-token"],
            "grant_type": "refresh_token",
        }
    )
    with closing(connect(host)) as conn:
        conn.request("POST", route, body, {"Content-Type": "application/x-www-form-urlencoded"})
        reply = conn.getresponse()
        raw = reply.read(65537)
    if reply.status != 200 or len(raw) > 65536:
        raise ValueError("Authorization refused")
    data = json.loads(raw)
    # Refuse a grant that can do more than send.
    if not isinstance(data, dict) or data.get("scope") != SCOPE:
        raise ValueError("Unexpected scope")
    token = data.get("access_token")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]{1,4096}={0,2}", token):
        raise ValueError("Invalid access token")
    return token


def expired(queued):
    return queued is not None and abs(time.time() - queued) > EXPIRY


def deliver(subject, text, stop=None, queued=None):
    """Make one attempt. "accepted" means Gmail took the message, not that Dot received it."""
    try:
        values = credentials()
    except (OSError, subprocess.SubprocessError, ValueError):
        return "keychain"
    if stop and stop.is_set():
        return "cancelled"
    try:
        token = authorize(values)
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return "authorization"
    message = EmailMessage(policy=SMTP)
    message["From"] = values["sender"]
    message["To"] = values["recipient"]
    message["Subject"] = subject
    message["Date"] = format_datetime(datetime.now(UTC))
    message.set_content(text)
    body = json.dumps({"raw": base64.urlsafe_b64encode(message.as_bytes()).decode()})
    host, route = SEND
    try:
        conn = connect(host)
    except OSError:
        return "connection"
    with closing(conn):
        if stop and stop.is_set():
            return "cancelled"
        if expired(queued):  # The Mac can sleep during any step above.
            return "expired"
        try:
            conn.request(
                "POST",
                route,
                body,
                {"Content-Type": "application/json", "Authorization": "Bearer " + token},
            )
            status = conn.getresponse().status
        except (OSError, http.client.HTTPException):
            return "unconfirmed"
    if status == 200:
        return "accepted"
    return "rejected" if 300 <= status < 500 else "unconfirmed"


def test():
    return deliver("Hangar 3-5: Test", f"{INTRO}\n\nThis is a test. Nothing is wrong.\n")


def valid(topic, incident, phase, ts, status):
    """SQLite column types do not stop a damaged row from holding arbitrary text."""
    return (
        type(incident) is int
        and 0 <= incident < (2**63 if topic == "memory" else 2**35)
        and phase in PHASES.get(topic, ())
        and type(ts) is float
        and 0 <= ts < 2**35
        and status in STATUSES
    )


def reserve(root, topic, incident, phase, now):
    """Record an email before sending it. Return its row, or None to skip it."""
    with closing(sqlite3.connect(root / DB, timeout=1)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS emails(id INTEGER PRIMARY KEY, topic TEXT,
            incident INTEGER, phase TEXT, ts REAL, status TEXT)""")
        saved = db.execute("SELECT topic, incident, phase, ts, status FROM emails").fetchall()
        # Check every row before filtering. A damaged topic could hide one that counts.
        if not all(valid(*row) for row in saved):
            raise ValueError("Invalid email record")
        if not valid(topic, incident, phase, float(now), "reserved"):
            raise ValueError("Invalid incident")
        saved = [row[1:] for row in saved if row[0] == topic]
        # A backward clock change must not extend a limit beyond one day.
        db.execute("UPDATE emails SET ts=? WHERE topic=? AND ts>?", (now, topic, now))
        earlier = [(p, s) for i, p, _, s in saved if i == incident]
        # An interrupted or unconfirmed email still counts. One that never left does not.
        recent = [p for _, p, ts, s in saved if ts > now - DAY and s in ("reserved", "accepted")]
        if topic == "memory" and (
            len(recent) >= MEMORY_LIMIT
            or (phase == "critical" and phase in recent)
            or (phase == "warning" and any(p != "resolved" for p in recent))
        ):
            return None
        if phase == "resolved" and all(s != "accepted" for _, s in earlier):
            return None
        # Memory repeats a severity as a reminder. Everything else is sent once.
        if (topic == "disk" or phase == "resolved") and any(p == phase for p, _ in earlier):
            return None
        # If a crash hides the outcome, count from the latest time it could have been sent.
        row = db.execute(
            "INSERT INTO emails(topic,incident,phase,ts,status) VALUES (?,?,?,?,?)",
            (topic, incident, phase, now + HOLD, "reserved"),
        ).lastrowid
        # Never drop the current incident or anything inside the rolling day.
        db.execute(
            "DELETE FROM emails WHERE topic=? AND incident<>? AND ts<=? AND id<=?-500",
            (topic, incident, now - DAY, row),
        )
    return row


def finish(root, row, outcome, now):
    """Restart the limits from the time the outcome was known."""
    status = "accepted" if outcome == "accepted" else "failed"
    if outcome in ("rejected", "unconfirmed"):
        status = "reserved"  # Gmail saw the request, so the reservation stands.
    with closing(sqlite3.connect(root / DB, timeout=1)) as db, db:
        db.execute("UPDATE emails SET status=?, ts=? WHERE id=?", (status, now, row))


class Mailer:
    """One worker sends in order. Callers only queue, so sampling never waits on email."""

    def __init__(self, root, report, send=deliver):
        self.root = root
        self.report = report
        self.send = send
        self.stop = threading.Event()
        self.jobs = queue.Queue(maxsize=8)
        self.worker = threading.Thread(target=self.work, daemon=True, name="dot-email")
        self.worker.start()

    def disk(self, opened, level, reason, free, now):
        def text():
            if level == "resolved":
                return "Disk space recovered", "At least 40 GiB stayed free for 5 minutes."
            return (
                f"Disk space {level}",
                f"Trigger: {reason}.\nAdvice for the owner: {ADVICE[reason]} "
                "Run hangar-3-5 inventory on the Mac to review storage.",
            )

        self.submit("disk", opened, level, now, text, free)

    def investigation(self, opened, phase, free, now, advice):
        """Advice is None for a failure, else text for a validated choice, never model output."""

        def text():
            return (
                "Disk investigation " + ("ready" if advice else "unavailable"),
                f"Advice for the owner: {advice} Run hangar-3-5 explain on the Mac for more."
                if advice
                else "No saved recommendation. Advice for the owner: Run hangar-3-5 history "
                "and hangar-3-5 inventory on the Mac.",
            )

        self.submit("disk", opened, "investigation-" + phase, now, text, free)

    def memory(self, opened, severity, now, category=None, *, reminder=False):
        def text():
            if severity == "resolved":
                return (
                    "Memory pressure recovered",
                    "Pressure was normal for 5 minutes. If it returns within a day, the next "
                    "email can be delayed. Alerts on the Mac continue.",
                )
            lead = (
                f"{category} lead the usage Hangar could measure.\n"
                if category in memory.ADVICE
                else ""
            )
            return (
                f"Memory pressure {'still ' if reminder else ''}{severity}",
                f"{lead}Advice for the owner: {memory.ADVICE.get(category, memory.GENERIC)} "
                "Check Memory in Activity Monitor.",
            )

        self.submit("memory", opened, severity, int(now), text)

    def submit(self, topic, incident, phase, now, text, free=None):
        try:
            self.jobs.put_nowait((time.time(), topic, incident, phase, now, text, free))
        except queue.Full:
            self.report("Dot email busy. Skipped this update.")

    def work(self):
        while not self.stop.is_set():
            job = self.jobs.get()
            if job is None:
                return
            try:
                self.handle(*job)
            except Exception:
                # Never put storage or transport details in system logs.
                self.report("Dot email state unavailable. Local alerts remain active.")
            finally:
                self.jobs.task_done()

    def handle(self, queued, topic, incident, phase, now, text, free):
        title, details = text()
        row = reserve(self.root, topic, incident, phase, time.time())
        if row is None:
            return
        name = f"{topic}-{incident}"
        measured = "" if free is None else f"Free space at detection: {free / GIB:.1f} GiB\n"
        body = (
            f"{INTRO}\n\n{title}\n{measured}{details}\n\n"
            f"Detected: {datetime.fromtimestamp(now, UTC):%Y-%m-%d %H:%M} UTC\nIncident: {name}\n"
        )
        outcome = "expired"
        for delay in DELAYS:
            if self.stop.wait(delay):
                outcome = "cancelled"
                break
            if expired(queued):
                outcome = "expired"
                break
            outcome = self.send(f"Hangar 3-5: {title} [{name}]", body, self.stop, queued)
            if outcome not in UNSENT:
                break
        finish(self.root, row, outcome, time.time())
        if outcome != "accepted" and not self.stop.is_set():
            self.report(f"Dot email not confirmed. {RESULTS[outcome]}")

    def close(self):
        self.stop.set()
        try:
            self.jobs.put_nowait(None)  # Wake an idle worker.
        except queue.Full:
            pass  # A busy worker checks stop next.
        self.worker.join(timeout=4)
