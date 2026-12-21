# OpenObserve disk history

This example targets one Mac. The watcher never starts the exporter. The Collector example binds only to loopback and writes a test file. It has no backend connection.

## Verify without a server

From the checkout, use Python 3.11 or newer and the official Collector Contrib 0.159.0 binary.

```sh
/path/to/otelcol-contrib --version
python3 -m unittest tests.test_export
python3 -m evals.collector /path/to/otelcol-contrib
```

The runtime check uses a temporary directory, an ephemeral loopback port and synthetic points. It checks original timestamps, rejects unwanted metrics and exemplar-bearing points, and checks that private metadata is absent after resource reconstruction. The dashboard test runs the SQL against duplicate and synthetic fixtures using SQLite. Live OpenObserve query semantics and rendering require separate verification.

## Contract

The exporter posts OTLP/HTTP JSON to the exact HTTPS path `/otlp/hangar/v1/metrics` with a dedicated bearer token. It uses the interpreter’s default OpenSSL CA bundle, no proxy, and no redirects. These gauges have no client-supplied labels. Timestamps are the original sample or transition seconds converted to nanoseconds.

| OTLP name | Meaning |
| --- | --- |
| `hangar.disk.free.bytes` | Available bytes used by local alerts |
| `hangar.disk.important.bytes` | Optional macOS important-usage estimate |
| `hangar.disk.transition` | 0 resolved, 1 warning, 2 high, 3 critical |

The gateway retains only the synthetic boolean, defaulting to false. No identity, reason text, scan results, instructions or arbitrary attributes are required. The dashboard expects normalized underscore stream names and `telemetry_synthetic`. Its capacity panels show minimum readings per original timestamp. The incident table shows the highest transition per second, so duplicate delivery cannot inflate incident counts. Two transitions in one second collapse to the higher severity.

## Before activation

1. Confirm the deployed gateway source, backend version, ingestion age limit, listener and storage budgets, and rollback procedure. Keep this receiver isolated from other pipelines.
2. Provide a dedicated authenticated TLS route for POST on the exact path above. Reject missing or invalid tokens, strip Authorization, limit request size and forward only to the dedicated loopback receiver at `/v1/metrics`. Keep backend credentials on the server.
3. Adapt the sanitizer in `collector.yaml` to the site's pinned Collector. Replace the fixture sink with a synchronous backend exporter after sanitization with a bounded timeout and no batch or queue, so the Mac retains pending points during outages. Keep its credentials on the server. Prove the synthetic marker survives, private fields disappear, timestamps are accepted, and the real query results match the dashboard. Import only `dashboard.json` into an approved OpenObserve instance. A gateway acknowledgment alone cannot verify backend storage.
4. Verify the installed interpreter trusts the gateway certificate with a token-free TLS handshake. To enable delivery, configure a login Keychain generic password with service `local.hangar-3-5.export`, account equal to the lowercase gateway DNS name and password equal to the dedicated token. Use the hidden prompt from `/usr/bin/security add-generic-password -s local.hangar-3-5.export -a gateway.example.org -w` with the real host substituted and `-w` last. Run `hangar-export init` once after the watcher has saved a sample. Enter only the DNS name, without scheme, port or path. This seeds both cursors at the current end without sending history.
5. Build the local permission app as described below. Keep the monitor running.

## Signed Mac export agent

The optional exporter app has its own version (1.5.0). The 1.6.0 monitor adds local health history without changing the disk export contract. You can run the monitor without building this app. The repository contains source only. To use scheduled export, build and sign your own copy on the target Mac.

For app failures, filter Console by subsystem `local.hangar-3-5.export.app` and
category `exporter`. The app logs fixed failure messages only. Gateway addresses,
paths, child output and readings stay out of these messages.

First complete initialization above. The builder needs the Swift compiler, one valid Apple Development signing identity and a Python installation whose base prefix contains its matching versioned executable. Check those locally. Keep the identity listing private.

```sh
xcrun --find swiftc
security find-identity -v -p codesigning
```

From the project root, create an isolated build environment with a symlink to the base interpreter. Use the Python installation that trusts your gateway. No additional packages are needed for this build.

```sh
python3 -m venv --symlinks .venv-export
output=$(mktemp -d)
.venv-export/bin/python -I macos/build.py "$output"
```

The builder reads the initialized hostname and seals it, the interpreter
path and the Python payload inside the signed app. Keep the build private.
The external Python runtime and standard library must remain trusted. Site packages
and user Python configuration are disabled when the app starts the exporter.

Install `$output/Hangar 3-5 Export.app` in `~/Applications` and open it from Finder.
Allow Local Network access for this app. Opening the app tests TLS only.
Before switching jobs, test the app executable with `--probe` in a temporary
one-shot login agent outside LaunchAgents with the same associated bundle identifier and a distinct
label. Require exit zero, then unload the probe.

### First installation

Only after the probe succeeds, create the login agent. Bootstrapping starts delivery immediately. Use these commands only when there is no existing export job or plist.

```sh
agent="$HOME/Library/LaunchAgents/local.hangar-3-5.export.plist"
mkdir -p "$HOME/Library/LaunchAgents"
(set -C; hangar-export plist > "$agent") &&
  plutil -lint "$agent" &&
  launchctl bootstrap "gui/$(id -u)" "$agent"
hangar-export status
```

Verify two scheduled deliveries in backend storage. To stop delivery, unload this agent with `launchctl bootout "gui/$(id -u)" "$agent"` and move the plist out of LaunchAgents. Leave the monitor running.

### Replacing an existing job

Back up the existing export plist. Generate the new one with the updated
`hangar-export plist` and verify it using `plutil -lint`. Unload and replace only
`local.hangar-3-5.export` in the logged-in user's launchd domain. Verify two
scheduled deliveries against storage, allowing up to fifteen minutes for
backoff. Avoid manual sends during verification. If delivery fails, unload the
replacement, restore and bootstrap the previous plist, then verify its original
arguments and schedule. This preserves pending data but
does not fix a prior network denial. Never initialize again during an upgrade.

Inspect the launchd exit code for failures before delivery. Code 1 can mean a delivery failure or timeout. Code 69 indicates
an OS or connection error, 70 a launcher failure, 74 a database error, 75
lock contention and 78 a configuration or signature problem. Delivery errors
are recorded in the export state.

The app uses the matching versioned executable under the base Python prefix. Check it after Homebrew updates.
Rebuild and sign after changing the gateway, runtime or exporter, or before
the signing certificate expires. Keep the same bundle identifier and signing
team and recheck access after replacement. This local build is not notarized
for distribution.

## Delivery semantics

The independent agent reads up to 128 samples and 128 events per run from the watcher's retained history. It closes the read-only connection before Keychain or HTTPS. There is no second spool. A row older than four hours at batch selection expires. Recovery after a prolonged outage can take several runs and some rows can expire before replay. Future timestamps and events predating initialization are skipped. A clock reset before initialization time therefore suspends valid exports until the clock catches up. Watcher write failures can leave gaps.

Private `export.json` in the existing Application Support directory stores the host, database identity and separate row positions. `samples` and `events` are positions, not delivered counts. `lost` counts missing row IDs, `expired` counts old rows, and `invalid` counts skipped rows. Replacement or cursor regression increments `resets` and starts at the new end. Retain the state file across updates. A failed position write after acceptance can replay points.

A 25-second process watchdog can interrupt an attempt before state is saved. Network errors, certificate verification failures, authentication problems and transient HTTP responses keep exportable rows pending with backoff from one to fifteen minutes. The exporter still accounts for missing row IDs and skips expired or invalid rows before the first pending point. HTTP 400 and 500 also retry within the four-hour window because the synchronous gateway may return them on backend failures. A malformed batch can consequently delay later points until it expires. Partial or permanent rejections advance positions and increment the corresponding batch counter. Malformed success responses count as rejected. `last_accept` is the latest gateway acceptance time in Unix seconds. A disabled exporter, a locked Keychain or an unavailable gateway cannot suppress Mac alerts.
