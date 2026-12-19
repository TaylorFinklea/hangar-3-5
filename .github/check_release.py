"""Validate the CLI tag and the exact wheel produced by this workflow run."""

import hashlib
import re
import sys
import tomllib
from email.parser import BytesParser
from pathlib import Path
from zipfile import ZipFile

tag = sys.argv[1]
version = tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"]
if not re.fullmatch(r"v(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}", tag) or tag != f"v{version}":
    raise SystemExit("Expected vMAJOR.MINOR.PATCH matching the CLI version")

wheel = Path("dist", f"hangar_3_5-{version}-py3-none-any.whl")
if list(wheel.parent.glob("*.whl")) != [wheel] or not wheel.is_file():
    raise SystemExit("Expected exactly the matching CLI wheel")
with ZipFile(wheel) as archive:
    metadata = BytesParser().parsebytes(archive.read(f"hangar_3_5-{version}.dist-info/METADATA"))
    if metadata["Name"] != "hangar-3-5" or metadata["Version"] != version or archive.testzip():
        raise SystemExit("Invalid wheel content")
print(f"sha256={hashlib.sha256(wheel.read_bytes()).hexdigest()}")
print(f"wheel={wheel.name}")
