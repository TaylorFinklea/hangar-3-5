"""Start at most one background inventory, only while the Mac is quiet."""

import math
import os
import threading
import time

from . import history, inventory, macos
from .engine import GIB

MIN_IDLE = 600
SPACING = 6 * 3600
SNAPSHOT = history.SNAPSHOT


def quiet():
    try:
        seconds = macos.idle_seconds()
        cpus = os.cpu_count()
        return (
            math.isfinite(seconds)
            and seconds >= MIN_IDLE
            and bool(cpus)
            and 0 <= os.getloadavg()[0] < cpus * 0.5
            and macos.available() >= 10 * GIB
        )
    except (OSError, AttributeError, ValueError):
        return False


def due(path):
    try:
        age = time.time() - path.stat().st_mtime
        return age >= SPACING or age < 0
    except FileNotFoundError:
        return True


class Scheduler:
    def __init__(self):
        self.worker = None
        self.stop = threading.Event()
        self.retry_after = 0

    def eligible(self):
        return not self.stop.is_set() and quiet()

    def collect(self, root, report):
        path = root / SNAPSHOT
        try:
            if time.monotonic() < self.retry_after or not due(path) or not self.eligible():
                return
            with inventory.scan_lock(root):
                # Back off even if the walk itself pushes load over the cutoff.
                self.retry_after = time.monotonic() + 15 * 60
                rows = list(inventory.scan(guard=self.eligible))
                if self.eligible():
                    history.save(root, rows, macos.available())
        except (inventory.Interrupted, BlockingIOError):
            return
        except (ValueError, OSError) as exc:
            report(f"Idle inventory unavailable: {exc}")

    def close(self):
        self.stop.set()
        if self.worker and self.worker.is_alive():
            self.worker.join(timeout=2)

    def consider(self, root, report):
        if self.worker and self.worker.is_alive():
            return
        self.worker = threading.Thread(
            target=self.collect, args=(root, report), name="idle-inventory", daemon=True
        )
        try:
            self.worker.start()
        except RuntimeError as exc:
            report(f"Cannot start inventory: {exc}")
