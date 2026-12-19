"""Exercise the pinned Collector with local, synthetic OTLP only."""

import argparse
import http.client
import json
import socket
import subprocess
import tempfile
import time
from contextlib import closing
from pathlib import Path

from hangar import export

CONFIG = Path(__file__).resolve().parents[1] / "integrations/openobserve/collector.yaml"


def fixture():
    now = int(time.time())
    rows = {"samples": [(1, now, 4096, 8192)], "events": [(1, now, "critical")]}
    raw = export.encode(rows, dict(samples=0, events=0, started=now, lost=0), now)
    request = json.loads(raw)
    resource = request["resourceMetrics"][0]
    scope = resource["scopeMetrics"][0]
    metrics = scope["metrics"]
    tags = [dict(key="private", value={"stringValue": "CANARY"})]
    resource["resource"] = dict(
        attributes=tags, entityRefs=[{"type": "CANARY", "idKeys": ["private"]}]
    )
    resource["schemaUrl"] = "CANARY"
    scope["scope"] = dict(name="CANARY", version="CANARY", attributes=tags)
    scope["schemaUrl"] = "CANARY"
    for metric in metrics:
        metric.update(description="CANARY", unit="CANARY", metadata=tags)
        metric["gauge"]["dataPoints"][0].update(attributes=tags)
    metrics.extend(
        [
            dict(name="CANARY", gauge={"dataPoints": [{"asInt": "9"}]}),
            dict(
                name="hangar.disk.transition",
                gauge={
                    "dataPoints": [
                        {"asInt": "0", "flags": 1, "timeUnixNano": str(now * 10**9)},
                        {"asInt": "99"},
                        {"asInt": "-1"},
                        {"asDouble": 1.5},
                        {"asInt": "2", "exemplars": [{"filteredAttributes": tags, "asInt": "17"}]},
                    ]
                },
            ),
            dict(name="hangar.disk.free.bytes", sum={"dataPoints": [{"asInt": "1111"}]}),
        ]
    )
    for flag in ({"boolValue": True}, {"stringValue": "CANARY"}):
        request["resourceMetrics"].append(
            dict(
                resource={"attributes": [{"key": "telemetry.synthetic", "value": flag}]},
                scopeMetrics=[
                    {
                        "metrics": [
                            dict(
                                name="hangar.disk.free.bytes",
                                gauge={
                                    "dataPoints": [
                                        {"asInt": "42", "timeUnixNano": str(now * 10**9)}
                                    ]
                                },
                            )
                        ]
                    }
                ],
            )
        )
    return now, json.dumps(request).encode()


def verify(raw, now):
    if "CANARY" in raw:
        raise ValueError("Unexpected private metadata")
    seen = []
    for line in raw.splitlines():
        for resource in json.loads(line)["resourceMetrics"]:
            attrs = resource["resource"]["attributes"]
            if len(attrs) != 1 or attrs[0]["key"] != "telemetry.synthetic":
                raise ValueError("Unexpected resource")
            flag = attrs[0]["value"]["boolValue"]
            for scope in resource["scopeMetrics"]:
                for metric in scope["metrics"]:
                    for point in metric["gauge"]["dataPoints"]:
                        if (
                            point.get("attributes")
                            or point.get("exemplars")
                            or int(point["timeUnixNano"]) != now * 10**9
                        ):
                            raise ValueError("Unexpected point metadata or time")
                        seen.append((flag, metric["name"], int(point["asInt"])))
    expected = [
        (False, "hangar.disk.free.bytes", 4096),
        (False, "hangar.disk.important.bytes", 8192),
        (False, "hangar.disk.transition", 3),
        (True, "hangar.disk.free.bytes", 42),
    ]
    if sorted(seen) != sorted(expected):
        raise ValueError("Unexpected points")


def run(binary):
    version = subprocess.check_output([binary, "--version"], text=True).strip()
    if version.split()[-1] != "0.159.0":
        raise ValueError("Use otelcol-contrib 0.159.0")
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        config = root / "test.yaml"
        config.write_text(CONFIG.read_text().replace("127.0.0.1:14318", f"127.0.0.1:{port}"))
        now, body = fixture()
        with subprocess.Popen([binary, "--config", str(config)], cwd=root, env={}) as process:
            try:
                with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=3)) as conn:
                    for _ in range(100):
                        if process.poll() is not None:
                            raise RuntimeError("Collector stopped")
                        try:
                            conn.connect()
                            break
                        except ConnectionRefusedError:
                            time.sleep(0.05)
                    else:
                        raise RuntimeError("Collector did not start")
                    conn.request("POST", "/v1/metrics", body, {"Content-Type": "application/json"})
                    reply = conn.getresponse()
                    if export.response(reply.status, reply.read()) != "accepted":
                        raise ValueError("Fixture not accepted")
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    raise
        verify((root / "sanitized.json").read_text(), now)
        print("Collector verified: allowlist, metadata removal, timestamps and synthetic label")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary", type=Path)
    run(parser.parse_args().binary.resolve())
