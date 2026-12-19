"""Exercise the isolated entry point with an offline, disposable payload."""

import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class AppRunner(unittest.TestCase):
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
