"""Optional background investigation. Sampling and alerting never wait on Codex."""

import copy
import json
import queue
import sqlite3
import threading
import time
from contextlib import closing

from . import deck, evidence, inventory, luna, macos, phone
from .engine import GIB

DB = "investigations.sqlite3"
LIMIT = 3


def claim(root, opened, phase, now):
    """Reserve an attempt before starting any external process, even on failure."""
    with closing(sqlite3.connect(root / DB, timeout=1)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS attempts(
            opened INTEGER, phase TEXT, ts INTEGER, status TEXT, result TEXT,
            PRIMARY KEY(opened,phase))""")
        count = db.execute("SELECT COUNT(*) FROM attempts WHERE ts>?", (now - 86400,)).fetchone()[0]
        if count >= LIMIT:
            return False
        inserted = db.execute(
            "INSERT OR IGNORE INTO attempts VALUES (?,?,?,'claimed',NULL)", (opened, phase, now)
        ).rowcount
        db.execute(
            """DELETE FROM attempts WHERE rowid NOT IN
            (SELECT rowid FROM attempts ORDER BY rowid DESC LIMIT 50) AND ts<=?""",
            (now - 86400,),
        )
        return bool(inserted)


def finish(root, opened, phase, status, report=None):
    with closing(sqlite3.connect(root / DB, timeout=1)) as db, db:
        db.execute(
            "UPDATE attempts SET status=?,result=? WHERE opened=? AND phase=?",
            (status, json.dumps(report) if report else None, opened, phase),
        )


def latest(root, *, before=None):
    path = root / DB
    if not path.exists():
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='attempts'"
        ).fetchone():
            return None
        query = "SELECT ts,status,result,rowid FROM attempts"
        params = ()
        if before is not None:
            query += " WHERE status='ready' AND rowid < ?"
            params = (before,)
        return db.execute(query + " ORDER BY rowid DESC LIMIT 1", params).fetchone()


class Investigator:
    def __init__(
        self,
        root,
        report,
        notify=macos.notify,
        *,
        ntfy=False,
        critical_scan=False,
        reports=False,
        mailer=None,
    ):
        self.mailer = mailer
        self.critical_scan = critical_scan
        self.reports = reports
        self.ntfy = ntfy
        self.root = root
        self.report = report
        self.notify = notify
        self.stop = threading.Event()
        self.jobs = queue.Queue(maxsize=2)
        self.worker = threading.Thread(target=self.work, daemon=True, name="disk-investigator")
        self.worker.start()

    def submit(self, state, opening):
        if not opening and state.peak != 3:
            return
        try:
            self.jobs.put_nowait((copy.deepcopy(state), "opening" if opening else "critical"))
        except queue.Full:
            self.report("Investigator busy. Skipped this transition.")

    def work(self):
        while not self.stop.is_set():
            try:
                job = self.jobs.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.handle(*job)
            except Exception:
                # Never put unexpected child output in system logs.
                self.report("Investigation unavailable. Local alerts remain active.")
            finally:
                self.jobs.task_done()

    def handle(self, state, phase):
        detected, free = state.samples[-1]
        if self.stop.is_set() or free < GIB or macos.available() < GIB:
            return
        claimed = int(time.time())
        if not claim(self.root, state.opened, phase, claimed):
            return
        result = packet = None
        try:
            scan = self.critical_scan and state.peak == 3
            packet = evidence.build(self.root, state, diagnostic_stop=self.stop if scan else None)
            if self.stop.is_set() or macos.available() < GIB:
                raise inventory.Interrupted
            ranked = luna.investigate(packet, self.stop)
            choices = evidence.options(packet)
            keys = evidence.validate({"ranked": ranked}, choices)
            result = {"packet": packet, "ranked": keys}
        except inventory.Interrupted:
            finish(self.root, state.opened, phase, "unavailable")
            return
        except Exception:
            self.report("Luna unavailable. No retry for this transition.")
        try:
            finish(self.root, state.opened, phase, "ready" if result else "unavailable", result)
        except (sqlite3.Error, OSError):
            self.send_phone("Disk investigation could not be saved. Check local disk history.")
            self.send_dot(state, phase)
            raise
        if not result:
            self.send_phone("Disk investigation unavailable. Check local disk history.")
            self.send_dot(state, phase)
        elif not self.stop.is_set():
            packet = result["packet"]
            self.notify("Disk investigation ready. Run hangar-3-5 explain.")
            action = choices[keys[0]]
            if not keys[0].startswith("review_"):
                inspection = next((k for k in keys if k.startswith("review_")), None)
                if inspection:
                    action += " " + choices[inspection]
            self.send_phone(
                f"{packet['severity'].upper()} · {free / GIB:.2f} GiB free at detection. "
                f"{evidence.growth_note(packet, keys)}"
                f"{action} More on Mac: hangar-3-5 explain"
            )
            self.send_dot(state, phase, action)

        if self.reports and not self.stop.is_set():
            try:
                deck.publish(state.opened, phase, detected, packet, result)
            except Exception:
                self.report(
                    "Harness Deck report or follow-up unavailable. Check hangar-3-5 explain."
                )

    def send_phone(self, message):
        if self.ntfy and not self.stop.is_set() and not phone.publish(message, self.stop):
            if not self.stop.is_set():
                self.report("Phone delivery unconfirmed. No retry.")

    def send_dot(self, state, phase, advice=None):
        if self.mailer and not self.stop.is_set():
            detected, free = state.samples[-1]
            self.mailer.investigation(state.opened, phase, free, detected, advice)

    def close(self):
        self.stop.set()
        self.worker.join(timeout=4)
