"""Native capacity measurements and local notifications without a runtime dependency."""

import ctypes as c
import os
import subprocess
import sys
from functools import lru_cache

VOLUME = "/System/Volumes/Data"


def available():
    s = os.statvfs(VOLUME)
    return s.f_bavail * s.f_frsize


@lru_cache(maxsize=1)
def _core():
    lib = c.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    ptr = c.c_void_p
    for name, result, args in (
        (
            "CFURLCreateFromFileSystemRepresentation",
            ptr,
            [ptr, c.c_char_p, c.c_long, c.c_bool],
        ),
        ("CFURLCopyResourcePropertyForKey", c.c_bool, [ptr, ptr, ptr, ptr]),
        ("CFNumberGetValue", c.c_bool, [ptr, c.c_long, ptr]),
        ("CFRelease", None, [ptr]),
    ):
        fn = getattr(lib, name)
        fn.restype = result
        fn.argtypes = args
    return lib


def important():
    """Optional APFS context. Never use this estimate to suppress a critical alert."""
    try:
        lib = _core()
        key = c.c_void_p.in_dll(lib, "kCFURLVolumeAvailableCapacityForImportantUsageKey")
    except (AttributeError, ValueError, OSError):
        return None
    path = os.fsencode(VOLUME)
    url = lib.CFURLCreateFromFileSystemRepresentation(None, path, len(path), True)
    if not url:
        return None
    value = c.c_void_p()
    result = c.c_int64()
    try:
        if (
            lib.CFURLCopyResourcePropertyForKey(url, key, c.byref(value), None)
            and value.value
            and lib.CFNumberGetValue(value, 4, c.byref(result))
        ):  # kCFNumberSInt64Type
            return result.value
    finally:
        if value.value:
            lib.CFRelease(value)
        lib.CFRelease(url)
    return None


def notify(message):
    script = 'on run argv\ndisplay notification (item 1 of argv) with title "Hangar 3-5"\nend run'
    try:
        subprocess.run(
            ["/usr/bin/osascript", "-e", script, message],
            timeout=5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        print("Notification failed:", message, file=sys.stderr)
        return False
    return True


@lru_cache(maxsize=1)
def _seconds_since_event():
    lib = c.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    fn = lib.CGEventSourceSecondsSinceLastEventType
    fn.argtypes = [c.c_int32, c.c_uint32]
    fn.restype = c.c_double
    return fn


def idle_seconds():
    # Combined session state, all input types. No individual events are read.
    return _seconds_since_event()(0, 0xFFFFFFFF)
