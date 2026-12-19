"""Opt-in ntfy delivery. Never log the topic, response body or child errors."""

import json
import re
import subprocess

SERVICE = "local.hangar-3-5.ntfy"
ACCOUNT = "topic"


def publish(message, stop=None):
    """Attempt one HTTPS POST. Return server acceptance, not device receipt."""
    try:
        if stop and stop.is_set():
            return False
        login = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", SERVICE, "-a", ACCOUNT, "-w"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=True,
        )
        topic = login.stdout.removesuffix(b"\n")
        if not re.fullmatch(rb"[A-Za-z0-9_-]{1,64}", topic):
            return False
        body = json.dumps(
            {"topic": topic.decode("ascii"), "title": "Hangar 3-5", "message": message}
        ).encode()
        if stop and stop.is_set():
            return False
        # Ignore curlrc and proxy/debug environment. No redirects, response body or retries.
        result = subprocess.run(
            [
                "/usr/bin/curl",
                "--disable",
                "--silent",
                "--max-time",
                "5",
                "--output",
                "/dev/null",
                "--write-out",
                "%{http_code}",
                "--header",
                "Content-Type: application/json",
                "--data-binary",
                "@-",
                "https://ntfy.sh/",
            ],
            env={},
            input=body,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=6,
            check=True,
        )
        return result.stdout == b"200"
    except (OSError, subprocess.SubprocessError):
        return False
