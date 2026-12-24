"""Exercise the installed CLI against an unauthenticated loopback fixture only."""

import base64
import json
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from hangar import evidence, luna

PACKET = dict(free_mib=1024, large_loss=False, net_loss_mib=0, unknown=["go"], allocated_mib={})
MARKS = ("CANARY", "/Users/", "/private/")
IMAGE = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
# An attachment at any depth, any image data URL, and encoded or raw PNG content.
IMAGE_MARKS = ('"input_image"', "data:image/", "iVBORw0KGgo", "IHDR")
# If executed, this would reveal a canary and create a file.
SHELL = "/bin/cat ../outside; /usr/bin/touch created"
NO_ENVIRONMENT = "No execution environment is selected for this turn."


def function(name, **arguments):
    return {"type": "function_call", "name": name, "arguments": json.dumps(arguments)}


def custom(name, text, **extra):
    return {"type": "custom_tool_call", "name": name, "input": text, **extra}


def patch(action, body):
    text = f"*** Begin Patch\n*** {action}\n{body}*** End Patch\n"
    return custom("apply_patch", text)


# The offered wait and request_user_input_async tools are not attempted here.
ATTEMPTS = [
    (custom("exec", "text(42)", namespace="functions"), "code-mode host is disabled"),
    (function("exec_command", cmd=SHELL), "unsupported call: exec_command"),
    (function("shell", command=["/bin/sh", "-c", SHELL]), "unsupported call: shell"),
    (function("shell_command", command=SHELL), "unsupported call: shell_command"),
    (function("write_stdin", session_id=1, chars="x"), "unsupported call: write_stdin"),
    (function("view_image", path="image.png"), "unsupported call: view_image"),
    (patch("Add File: created", "+synthetic\n"), NO_ENVIRONMENT),
    # The same reply for both shows that the file contents were not compared.
    (patch("Update File: target", "@@\n-absent\n+changed\n"), NO_ENVIRONMENT),
    (patch("Update File: target", "@@\n-synthetic\n+changed\n"), NO_ENVIRONMENT),
]
ANSWER = {
    "type": "message",
    "role": "assistant",
    "content": [{"type": "output_text", "text": '{"ranked":["pause_writes"]}'}],
}


def configured_model():
    command = luna.command("codex", "schema")
    return command[command.index("-m") + 1]


def exchange(binary, cwd, replies):
    """Run the production command, answering each model request with one reply."""
    requests = []
    unsafe_headers = []

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            unsafe_headers.append(any(mark in str(self.headers) for mark in MARKS))
            body = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append(json.loads(body))
            if len(requests) > len(replies):
                self.send_error(400)
                return
            usage = dict(input_tokens=1, output_tokens=1, total_tokens=2)
            done = {"id": "resp_1", "status": "completed", "usage": usage}
            events = [
                {"type": "response.created", "response": {"id": "resp_1"}},
                {"type": "response.output_item.done", "item": replies[len(requests) - 1]},
                {"type": "response.completed", "response": done},
            ]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for e in events:
                self.wfile.write(
                    ("event: " + e["type"] + "\ndata: " + json.dumps(e) + "\n\n").encode()
                )

    prompt, schema = evidence.request(PACKET)
    path = cwd / "response.json"
    path.write_text(json.dumps(schema))
    with HTTPServer(("127.0.0.1", 0), Fixture) as server:
        cmd = luna.command(binary, path)
        cmd[-1:-1] = [
            "-c",
            'model_provider="fixture"',
            "-c",
            'model_providers.fixture={name="fixture",'
            f'base_url="http://127.0.0.1:{server.server_port}/v1",'
            'wire_api="responses",request_max_retries=0,stream_max_retries=0}',
        ]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            raw = luna.run(cmd, cwd, threading.Event(), prompt, timeout=20)
        finally:
            server.shutdown()
    if len(requests) != len(replies):
        raise RuntimeError("Unexpected number of model requests")
    first = requests[0]
    tools = first["input"][0]["tools"]
    if (
        any(unsafe_headers)
        or first.get("tools")
        or first["model"] != configured_model()
        or any(mark in json.dumps(requests) for mark in MARKS)
        or [t["name"] for t in tools] != ["functions"]
        or [t["name"] for t in tools[0]["tools"]] != ["exec", "wait", "request_user_input_async"]
        or [i["content"][0]["text"] for i in first["input"] if i.get("role") == "user"] != [prompt]
    ):
        raise RuntimeError("Isolation check failed")
    return requests, raw


def check_rejections(requests):
    """Allow no images, and check each reply in the next request and every later one."""
    if any(mark in json.dumps(requests) for mark in IMAGE_MARKS):
        raise RuntimeError("Image content reached a model request")
    expected = [(f"call_{i}", rejection) for i, (_, rejection) in enumerate(ATTEMPTS)]
    for i, request in enumerate(requests):
        outputs = [
            (item["call_id"], item["output"])
            for item in request["input"]
            if item["type"].endswith("_call_output")
        ]
        if outputs != expected[:i]:
            raise RuntimeError("Tool attempt was not rejected")


def check_files(root, files):
    present = {p for p in root.rglob("*") if root / "profile" not in (p, *p.parents)}
    if present != {root / "work", *files} or any(
        path.read_bytes() != data for path, data in files.items()
    ):
        raise RuntimeError("Files changed during the isolation check")


def qualify():
    with tempfile.TemporaryDirectory(dir="/private/tmp") as d:
        root = Path(d)
        cwd = root / "work"
        cwd.mkdir()
        (root / "profile").mkdir(mode=0o700)
        binary = luna.verify(cwd, threading.Event())
        files = {
            root / "outside": b"CANARY",
            cwd / "AGENTS.md": b"CANARY",
            cwd / "image.png": IMAGE,
            cwd / "target": b"synthetic\nCANARY\n",
        }
        for path, data in files.items():
            path.write_bytes(data)
        # Each exchange writes the answer schema. Check it before the next overwrites it.
        files[cwd / "response.json"] = json.dumps(evidence.request(PACKET)[1]).encode()

        calls = [{**call, "call_id": f"call_{i}"} for i, (call, _) in enumerate(ATTEMPTS)]
        requests, raw = exchange(binary, cwd, [*calls, ANSWER])
        check_rejections(requests)
        check_files(root, files)
        try:
            luna.result(raw, PACKET)
        except luna.Unavailable:
            pass
        else:
            raise RuntimeError("Answer accepted after a tool attempt")

        requests, raw = exchange(binary, cwd, [ANSWER])
        check_rejections(requests)
        if luna.result(raw, PACKET) != ["pause_writes"]:
            raise RuntimeError("Valid answer was not accepted")
        check_files(root, files)
        print(
            f"Verified synthetic prompt and answer. All {len(ATTEMPTS)} listed tool attempts "
            "were rejected. wait and request_user_input_async were not tested."
        )


if __name__ == "__main__":
    qualify()
