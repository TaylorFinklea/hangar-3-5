"""Entry point inside the signed bundle, run with Python -I -S -B."""

import os
import plistlib
import signal
import socket
import sqlite3
import ssl
import sys
from pathlib import Path


def main():
    os.umask(0o077)
    signal.alarm(25)
    resources = Path(__file__).resolve().parent
    with (resources.parent / "Info.plist").open("rb") as info:
        host = plistlib.load(info)["GatewayHost"]
    sys.path.insert(0, str(resources))
    from hangar import export

    export.host_name(host)
    if sys.argv[1:] == ["--probe"]:
        with socket.create_connection((host, 443), timeout=6) as connection:
            with ssl.create_default_context().wrap_socket(connection, server_hostname=host):
                return 0
    if sys.argv[1:] != ["--export"]:
        return 64
    result = export.once(export.monitor.HOME, expected_host=host)
    return 0 if result in ("accepted", "idle", "backoff") else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BlockingIOError:
        sys.exit(75)
    except ssl.SSLCertVerificationError:
        sys.exit(69)
    except (ValueError, KeyError, TypeError):
        sys.exit(78)
    except sqlite3.Error:
        sys.exit(74)
    except OSError:
        sys.exit(69)
