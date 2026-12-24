"""Narrow, opt-in Codex CLI adapter. Never log child output or credentials."""

import hashlib
import json
import os
import selectors
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from . import evidence, macos
from .engine import GIB

VERSION = "codex-cli 0.180.0"
FEATURES = "43433659d5a45f5622dd2ca9a70b5da622c6d3a7b8638448aa0d13ef35dd0d96"
DISABLED = """shell_tool unified_exec view_image hooks memories apps plugins browser_use
computer_use code_mode_host image_generation goals shell_snapshot chronicle incremental_tools
incremental_tools_legacy sleep_tool default_mode_request_user_input collaboration_modes
tool_suggest defer_async_user_messaging browser_use_external browser_use_full_cdp_access
in_app_browser in_app_local_automation remote_plugin model_catalog_lookup
external_agent_memory_import incremental_exec_tools statsig_gates"""
CONFIG = (
    "agents.enabled=false",
    'web_search="disabled"',
    "project_doc_max_bytes=0",
    "skills.include_instructions=false",
    'developer_instructions=""',
    "include_environment_context=false",
    "include_permissions_instructions=false",
    'approval_policy="never"',
    "mcp_servers={}",
    "include_apps_instructions=false",
)
FLAGS = [arg for name in DISABLED.split() for arg in ("--disable", name)]
FLAGS += [arg for key in CONFIG for arg in ("-c", key)]


class Unavailable(Exception):
    """Only fixed status codes may leave this module."""


def included(result):
    limits = result.get("rateLimits") or {}
    credits = limits.get("credits") or {}
    return (
        result.get("ordinaryUsageAllowed") is True
        and limits.get("limitId") == "codex"
        and limits.get("spendControlReached") is False
        and credits.get("hasCredits") is False
        and credits.get("unlimited") is False
    )


def run(args, cwd, stop, data="", *, rpc=False, timeout=12):
    """Bound all child processes, including a hung login check."""
    env = dict(
        HOME=str(cwd),
        CODEX_HOME=str(cwd.parent / "profile"),
        TMPDIR=str(cwd),
        PATH="/usr/bin:/bin",
        # Without an environment, patches fail before Codex reads the target file.
        # The read-only sandbox alone reveals paths and whether file contents match.
        CODEX_EXEC_SERVER_URL="none",
    )
    payload = data.encode()
    if len(payload) > 4096 or stop.is_set():
        raise Unavailable("cancelled")
    deadline = time.monotonic() + timeout
    with subprocess.Popen(
        args,
        cwd=cwd,
        env=env,
        start_new_session=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        try:
            if proc.stdin is None or proc.stdout is None:
                raise Unavailable("cli_failed")
            proc.stdin.write(payload)
            proc.stdin.flush()
            if not rpc:
                proc.stdin.close()
            output = b""
            logged_in = False
            limits = None
            with selectors.DefaultSelector() as sel:
                sel.register(proc.stdout, selectors.EVENT_READ)
                while time.monotonic() < deadline and not stop.is_set():
                    if not sel.select(0.2):
                        continue
                    part = os.read(proc.stdout.fileno(), 8192)
                    if not part:
                        if not rpc and proc.wait(timeout=1) == 0:
                            return output
                        raise Unavailable("cli_failed")
                    output += part
                    if len(output) > 131072:
                        raise Unavailable("output_limit")
                    if rpc:
                        for line in output.split(b"\n")[:-1]:
                            item = json.loads(line)
                            if item.get("id") == 3:
                                account = (item.get("result") or {}).get("account") or {}
                                if account.get("type") != "chatgpt":
                                    raise Unavailable("no_login")
                                logged_in = True
                            if item.get("id") == 2:
                                limits = item.get("result") or {}
                        if logged_in and limits is not None:
                            return limits
            raise Unavailable("cancelled" if stop.is_set() else "timeout")
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()


def command(binary, schema):
    return [
        binary,
        "exec",
        "--ignore-user-config",
        "--ignore-rules",
        "--ephemeral",
        "--skip-git-repo-check",
        "-s",
        "read-only",
        "-m",
        "gpt-6-luna",
        "-c",
        'model_reasoning_effort="medium"',
        *FLAGS,
        "--output-schema",
        str(schema),
        "--json",
        "-",
    ]


def result(raw, packet):
    answer = None
    disabled = False
    completed = False
    for line in raw.splitlines():
        event = json.loads(line)
        kind = event["type"]
        if kind in ("thread.started", "turn.started"):
            continue
        if kind == "turn.completed":
            completed = True
            continue
        if kind != "item.completed":
            raise Unavailable("unexpected_event")
        item = event["item"]
        if item["type"] == "error" and item.get("message", "").startswith(
            "Code Mode is unavailable because code-mode host is disabled."
        ):
            disabled = True
        elif item["type"] == "agent_message" and answer is None:
            answer = json.loads(item["text"])
        elif item["type"] != "reasoning":
            raise Unavailable("unexpected_item")
    if not disabled or not completed:
        raise Unavailable("unverified")
    return evidence.validate(answer, evidence.options(packet))


def verify(cwd, stop):
    """Reject an untested CLI version or feature set. Needs no login."""
    binary = (Path.home() / ".local/bin/codex").resolve(strict=True)
    if run([binary, "--version"], cwd, stop).decode().strip() != VERSION:
        raise Unavailable("cli_version")
    flags = run([binary, "features", "list", *FLAGS], cwd, stop)
    if hashlib.sha256(flags).hexdigest() != FEATURES:
        raise Unavailable("feature_drift")
    return binary


def preflight(cwd, stop):
    (cwd.parent / "profile").mkdir(mode=0o700)
    # Fresh private HOME excludes personal instructions, hooks, skills and project config.
    binary = verify(cwd, stop)
    auth = Path.home() / ".codex/auth.json"
    if (
        not auth.is_file()
        or auth.is_symlink()
        or auth.stat().st_uid != os.getuid()
        or auth.stat().st_mode & 0o077
    ):
        raise Unavailable("no_login")
    # Only Codex reads its own login. Never copy or parse its contents.
    (cwd.parent / "profile" / "auth.json").symlink_to(auth)
    messages = [
        {
            "method": "initialize",
            "id": 1,
            "params": {"clientInfo": {"name": "hangar", "version": "1"}},
        },
        {"method": "initialized"},
        {"method": "account/read", "id": 3, "params": {"refreshToken": False}},
        {"method": "account/rateLimits/read", "id": 2, "params": {}},
    ]
    limits = run(
        [binary, "app-server", "--stdio", *FLAGS],
        cwd,
        stop,
        "".join(json.dumps(m) + "\n" for m in messages),
        rpc=True,
    )
    if not included(limits):
        raise Unavailable("usage_unverified")
    return binary


def investigate(packet, stop):
    with tempfile.TemporaryDirectory(prefix="hangar-", dir="/private/tmp") as tmp:
        cwd = Path(tmp) / "work"
        cwd.mkdir()
        binary = preflight(cwd, stop)
        prompt, schema = evidence.request(packet)
        path = cwd / "response.json"
        path.write_text(json.dumps(schema))
        if macos.available() < GIB:
            raise Unavailable("low_space")
        return result(run(command(binary, path), cwd, stop, prompt, timeout=90), packet)
