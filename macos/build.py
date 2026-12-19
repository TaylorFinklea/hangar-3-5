"""Build a local Apple Development signed app in an empty output directory."""

import argparse
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from hangar import export  # noqa: E402


def build(output):
    interpreter = Path(sys.executable)
    # Avoid venv aliases and preserve Homebrew's stable opt prefix across patch updates.
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    runtime = Path(sys.base_prefix) / "bin" / version
    if not runtime.is_absolute() or not runtime.is_file() or not runtime.samefile(interpreter):
        raise ValueError("Missing Python runtime")
    host = export.load(export.monitor.HOME)["host"]
    app = output / f"{export.APP_NAME}.app"
    app.mkdir(mode=0o700)
    contents = app / "Contents"
    binary = contents / "MacOS/HangarExport"
    binary.parent.mkdir(parents=True)
    resources = contents / "Resources"
    package = resources / "hangar"
    package.mkdir(parents=True)
    for source in (ROOT / "hangar").glob("*.py"):
        shutil.copyfile(source, package / source.name)
    shutil.copyfile(ROOT / "macos/runner.py", resources / "runner.py")
    info = dict(
        CFBundleIdentifier=export.APP_ID,
        CFBundleName=export.APP_NAME,
        CFBundleDisplayName=export.APP_NAME,
        CFBundleExecutable=binary.name,
        CFBundlePackageType="APPL",
        CFBundleVersion="1",
        CFBundleShortVersionString="1.5.0",
        LSUIElement=True,
        NSLocalNetworkUsageDescription=(
            "Connect to your local OpenObserve gateway to send disk capacity and incident levels."
        ),
        GatewayHost=host,
        PythonRuntime=str(runtime),
    )
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))
    subprocess.run(["xcrun", "swiftc", "-O", ROOT / "macos/main.swift", "-o", binary], check=True)
    subprocess.run(
        ["codesign", "--options", "runtime", "--sign", "Apple Development:", app], check=True
    )
    subprocess.run(["codesign", "--verify", "--strict", "--deep", app], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    build(parser.parse_args().output)
