"""Local, best-effort readings. Keep optional sensors off the disk alert path."""

import ctypes as c
import json
import re
import sqlite3
import subprocess
import threading
import time
from contextlib import closing

DB = "mac-health.sqlite3"
WEEK = 7 * 86400
PRESSURE = {"1": "normal", "2": "warning", "4": "critical"}


def ticks():
    # mach/host_info.h HOST_CPU_LOAD_INFO, in CPU_STATE_* order.
    lib = c.CDLL("/usr/lib/libSystem.B.dylib")
    lib.mach_host_self.restype = c.c_uint
    task = c.c_uint.in_dll(lib, "mach_task_self_")
    counts = (c.c_uint * 4)()
    length = c.c_uint(4)
    host = c.c_uint(lib.mach_host_self())
    try:
        if lib.host_statistics(host, 3, counts, c.byref(length)) or length.value != 4:
            return None
        return time.time(), time.clock_gettime(time.CLOCK_UPTIME_RAW), tuple(counts)
    finally:
        lib.mach_port_deallocate(task, host)


def utilization(previous, current):
    if not previous or not current:
        return None
    elapsed = current[0] - previous[0]
    awake = current[1] - previous[1]
    if not 0 < elapsed <= 120 or awake <= 0 or abs(elapsed - awake) > 1:
        return None
    delta = [b - a for a, b in zip(previous[2], current[2], strict=True)]
    if min(delta) < 0 or not sum(delta):
        return None
    return round(100 * (sum(delta) - delta[2]) / sum(delta), 1)


def output(*args):
    return subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=5, text=True)


def pressure():
    return PRESSURE.get(
        output("/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level").strip()
    )


def battery():
    data = json.loads(output("/usr/sbin/system_profiler", "SPPowerDataType", "-json"))
    for item in data["SPPowerDataType"]:
        if "sppower_battery_health_info" not in item:
            continue
        health = item["sppower_battery_health_info"]
        capacity = health.get("sppower_battery_health_maximum_capacity")
        cycles = health.get("sppower_battery_cycle_count")
        condition = health.get("sppower_battery_health")
        if isinstance(capacity, str) and re.fullmatch(r"(100|[1-9]?\d)%", capacity):
            capacity = int(capacity[:-1])
        else:
            capacity = None
        if type(cycles) is not int or not 0 <= cycles < 100000:
            cycles = None
        if condition not in (
            "Good",
            "Normal",
            "Service Recommended",
            "Replace Soon",
            "Replace Now",
            "Service Battery",
            "Check Battery",
        ):
            condition = None
        return "present", capacity, cycles, condition
    # A successful ioreg query with no matching device emits zero bytes.
    if not output("/usr/sbin/ioreg", "-a", "-r", "-c", "AppleSmartBattery").strip():
        return "absent", None, None, None
    return "unknown", None, None, None


def optional(read):
    try:
        return read()
    except Exception:
        # An unexpected OS response must not suppress the other sensors.
        return None


def prepare(db):
    for table in (
        "readings(ts INTEGER PRIMARY KEY, cpu REAL, pressure TEXT)",
        "battery(ts INTEGER PRIMARY KEY, state TEXT, capacity INTEGER, cycles INTEGER, "
        "condition TEXT)",
        "memory_incident(id INTEGER PRIMARY KEY, severity TEXT, step INTEGER, noticed INTEGER)",
        # Separate so that older versions can still write memory_incident.
        "memory_identity(id INTEGER PRIMARY KEY, opened INTEGER, noticed INTEGER)",
    ):
        db.execute("CREATE TABLE IF NOT EXISTS " + table)
    # Older versions replace memory_incident without clearing the number that names it.
    db.execute(
        "CREATE TRIGGER IF NOT EXISTS memory_identity_expiry AFTER DELETE ON memory_incident "
        "BEGIN DELETE FROM memory_identity WHERE id = OLD.id; END"
    )


def save(root, now, cpu, level, power):
    with closing(sqlite3.connect(root / DB, timeout=1)) as db, db:
        prepare(db)
        db.execute("INSERT OR REPLACE INTO readings VALUES (?,?,?)", (now, cpu, level))
        if power:
            db.execute("INSERT OR REPLACE INTO battery VALUES (?,?,?,?,?)", (now, *power))
        for table, limit in (("readings", 10080), ("battery", 168)):
            db.execute(f"DELETE FROM {table} WHERE ts <= ? OR ts > ?", (now - WEEK, now))
            db.execute(
                f"DELETE FROM {table} WHERE ts <= (SELECT ts FROM {table} "
                "ORDER BY ts DESC LIMIT 1 OFFSET ?)",
                (limit,),
            )


def history(root, now, *, latest=False):
    path = root / DB
    if not path.exists() or not path.stat().st_size:
        return [], []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:

        def rows(table):
            sql = f"SELECT * FROM {table} WHERE ts > ? AND ts <= ? ORDER BY ts DESC"
            return db.execute(sql + (" LIMIT 1" if latest else ""), (now - WEEK, now)).fetchall()

        return rows("readings"), rows("battery")


class Sampler:
    def __init__(self, alerts=None):
        self.alerts = alerts
        self.previous = self.worker = self.last_power = None
        self.degraded = False

    def collect(self, root, report):
        clock, awake = time.time(), time.clock_gettime(time.CLOCK_UPTIME_RAW)
        level = optional(pressure)
        if self.alerts:
            # Before the slower battery reading and independent of saved readings.
            self.alerts.observe(root, clock, awake, level, report)
        try:
            now = int(clock)
            current = optional(ticks)
            cpu = utilization(self.previous, current)
            self.previous = current
            power = None
            if self.last_power is None:
                _, saved = history(root, now, latest=True)
                if saved:
                    self.last_power = saved[0][0]
            if self.last_power is None or not 0 <= now - self.last_power < 3600:
                power = optional(battery) or ("unknown", None, None, None)
                self.last_power = now
            save(root, now, cpu, level, power)
            self.degraded = False
        except Exception:
            if not self.degraded:
                report("Mac health sample unavailable.")
            self.degraded = True

    def consider(self, root, report):
        if self.worker and self.worker.is_alive():
            return
        try:
            self.worker = threading.Thread(target=self.collect, args=(root, report), daemon=True)
            self.worker.start()
        except RuntimeError:
            report("Mac health sampling unavailable.")
