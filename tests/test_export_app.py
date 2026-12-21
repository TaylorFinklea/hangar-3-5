"""Exercise the isolated entry point with an offline, disposable payload."""

import plistlib
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from hangar import export


class AppRunner(unittest.TestCase):
    def test_exporter_logs_only_fixed_failure_messages(self):
        source = (Path(__file__).parents[1] / "macos/main.swift").read_text()
        self.assertIn(f'Logger(subsystem: "{export.APP_ID}"', source)
        self.assertIn('category: "exporter"', source)
        calls = re.findall(r'logger\.error\("([A-Za-z ]+)"\)', source)
        self.assertEqual(source.count("logger."), len(calls))
        self.assertCountEqual(
            calls,
            [
                "Bundle validation failed",
                "Bundle validation failed",
                "Exporter configuration unavailable",
                "Failed to launch exporter",
                "Exporter process failed",
                "Gateway connection failed",
            ],
        )

    def test_fixed_modes_and_host(self):
        with tempfile.TemporaryDirectory() as temp:
            contents = Path(temp)
            resources = contents / "Resources"
            package = resources / "hangar"
            package.mkdir(parents=True)
            (contents / "Info.plist").write_bytes(plistlib.dumps({"GatewayHost": "a.example.org"}))
            runner = resources / "runner.py"
            runner.write_bytes((Path(__file__).parents[1] / "macos/runner.py").read_bytes())
            (package / "__init__.py").touch()
            (package / "export.py").write_text(
                "import sys\n"
                "assert sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode\n"
                "class monitor: HOME = None\n"
                "def host_name(host): assert host == 'a.example.org'\n"
                "def once(root, expected_host):\n"
                "    assert expected_host == 'a.example.org'\n"
                "    return 'accepted'\n"
            )
            for args, expected in [(["--export"], 0), (["--export", "elsewhere"], 64), ([], 64)]:
                result = subprocess.run(
                    [sys.executable, "-I", "-S", "-B", runner, *args], timeout=5, check=False
                )
                self.assertEqual(result.returncode, expected)
