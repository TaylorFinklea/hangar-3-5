"""Targeted storage measurements for manual and interruptible idle scans."""

import errno
import fcntl
import json
import os
import re
import stat
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

CATEGORIES = {
    "Xcode builds": "Library/Developer/Xcode/DerivedData",
    "Simulator devices": "Library/Developer/CoreSimulator/Devices",
    "Swift packages": "Library/Caches/org.swift.swiftpm",
    "Go builds": "Library/Caches/go-build",
    "Homebrew": "Library/Caches/Homebrew",
    "npm": ".npm/_cacache",
    "npx": ".npm/_npx",
    "pnpm": "Library/pnpm/store",
    "uv": ".cache/uv",
    "Cargo registry": ".cargo/registry",
    "Docker VM": "Library/Containers/com.docker.docker/Data/vms",
    "Ollama models": ".ollama/models",
    "Hugging Face models": ".cache/huggingface",
}


class Interrupted(Exception):
    """An idle scan lost eligibility. Discard the partial snapshot."""


@contextmanager
def scan_lock(root, *, manual=False):
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle = (root / "inventory.lock").open("a")
    except OSError as exc:
        if not manual or exc.errno != errno.ENOSPC:
            raise
        yield False
        return
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            if manual:
                raise ValueError("Inventory already running. Try again shortly.") from exc
            raise
        yield True


def write_json(path, data):
    tmp = NamedTemporaryFile(dir=path.parent, delete=False, mode="w")
    try:
        with tmp:
            json.dump(data, tmp)
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def measure(path, timeout, guard):
    args = ["/usr/bin/du", "-skx", str(path)]
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
    if guard is None:
        return subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            check=False,
            timeout=timeout,
        )

    # nice execs du in-place, so cancellation kills the actual directory walk.
    deadline = time.monotonic() + timeout
    with subprocess.Popen(
        ["/usr/bin/nice", "-n", "10", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
    ) as process:
        try:
            while guard():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(args, timeout)
                try:
                    data, _ = process.communicate(timeout=min(0.5, remaining))
                    return subprocess.CompletedProcess(args, process.returncode, data)
                except subprocess.TimeoutExpired:
                    continue
            raise Interrupted
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


SIMULATORS = "Simulator devices"
DEVICE = re.compile(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}")


def allocation(path, timeout, guard):
    result = measure(path, timeout, guard)
    if result.returncode:
        return "incomplete", None
    return "measured", int(result.stdout.split()[0]) * 1024


def simulators(path, deadline, guard):
    # Only one whole-root walk can account for hard links across devices.
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return "budget exhausted", None
    try:
        total = allocation(path, min(30, remaining * 0.7), guard)
        if total[0] == "measured":
            return total
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        pass
    measured = devices = 0
    unknown_coverage = False
    with os.scandir(path) as entries:
        for entry in entries:
            if guard is not None and not guard():
                raise Interrupted
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return f"partial: {measured} measured, coverage and total unknown", None
            if not DEVICE.fullmatch(entry.name):
                continue
            try:
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    continue
                device = Path(entry.path)
                if device.resolve() != device or device.stat().st_dev != path.stat().st_dev:
                    continue
            except (OSError, RuntimeError):
                unknown_coverage = True
                continue
            devices += 1
            if devices > 128:
                continue
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return f"partial: {measured} measured, coverage and total unknown", None
                status, _ = allocation(device, min(1, remaining), guard)
                measured += status == "measured"
            except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
                continue
    if unknown_coverage:
        return f"partial: {measured} measured, coverage and total unknown", None
    return f"partial: {measured}/{devices} devices measured, total unknown", None


def scan(home=None, budget=60, guard=None):
    home = home or Path.home()
    deadline = time.monotonic() + budget
    for name, relative in sorted(CATEGORIES.items(), key=lambda item: item[0] == SIMULATORS):
        if guard is not None:
            if not guard():
                raise Interrupted
            if relative.startswith("Library/Containers/"):
                yield name, "manual only", None
                continue
        path = home / relative
        try:
            if path.resolve() != path or not stat.S_ISDIR(path.stat().st_mode):
                yield name, "skipped", None
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                yield name, "budget exhausted", None
                continue
            if name == SIMULATORS:
                status, value = simulators(path, deadline, guard)
            else:
                status, value = allocation(path, min(10, remaining), guard)
            yield name, status, value
        except FileNotFoundError:
            yield name, "missing", None
        except subprocess.TimeoutExpired:
            yield name, "timeout", None
        except (OSError, ValueError, IndexError, RuntimeError):
            yield name, "incomplete", None
