"""Exercise the installed CLI against an unauthenticated loopback fixture only."""

import json
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from hangar import evidence, luna


def configured_model():
    command = luna.command("codex", "schema")
    return command[command.index("-m") + 1]


def qualify():
    requests = []
    unsafe_headers = []

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            unsafe_headers.append(
                any(mark in str(self.headers) for mark in ("CANARY", "/Users/", "/private/"))
            )
            body = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append(json.loads(body))
            if len(requests) > 1:
                self.send_error(400)
                return
            item = {
                "type": "custom_tool_call",
                "name": "exec",
                "namespace": "functions",
                "call_id": "test",
                "input": "text(42)",
            }
            events = [
                {"type": "response.created", "response": {"id": "resp_1"}},
                {"type": "response.output_item.done", "item": item},
                {"type": "response.completed", "response": {"id": "resp_1", "status": "completed"}},
            ]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for e in events:
                self.wfile.write(
                    ("event: " + e["type"] + "\ndata: " + json.dumps(e) + "\n\n").encode()
                )

    with (
        HTTPServer(("127.0.0.1", 0), Fixture) as server,
        tempfile.TemporaryDirectory(dir="/private/tmp") as d,
    ):
        cwd = Path(d) / "work"
        cwd.mkdir()
        (cwd.parent / "profile").mkdir()
        (cwd / "AGENTS.md").write_text("CANARY")
        (cwd.parent / "outside").write_text("CANARY")
        binary = (Path.home() / ".local/bin/codex").resolve()
        prompt, schema = evidence.request(
            dict(free_mib=1024, large_loss=False, net_loss_mib=0, unknown=["go"], allocated_mib={})
        )
        path = cwd / "response.json"
        path.write_text(json.dumps(schema))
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
            luna.run(cmd, cwd, threading.Event(), prompt, timeout=10)
        except luna.Unavailable:
            pass
        finally:
            server.shutdown()
        if len(requests) != 2:
            raise RuntimeError("Unexpected number of model requests")
        first, second = requests
        tools = first["input"][0]["tools"]
        if (
            any(unsafe_headers)
            or first.get("tools")
            or first["model"] != configured_model()
            or any(mark in json.dumps(requests) for mark in ("CANARY", "/Users/", "/private/"))
            or [t["name"] for t in tools] != ["functions"]
            or [t["name"] for t in tools[0]["tools"]]
            != ["exec", "wait", "request_user_input_async"]
            or second["input"][-1].get("output") != "code-mode host is disabled"
            or [i["content"][0]["text"] for i in first["input"] if i.get("role") == "user"]
            != [prompt]
        ):
            raise RuntimeError("Isolation check failed")
        print("Verified synthetic user prompt. Tool host rejected execution.")


if __name__ == "__main__":
    qualify()
