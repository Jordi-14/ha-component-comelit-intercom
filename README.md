# Comelit Intercom — 2.0 beta

Native local ICONA Bridge integration for **Home Assistant 2026.12.2+**.
Branch: `beta/full-intercom-v2`, version **2.0.0b8**.
Read the [test and rollback guide](docs/beta_testing.md) before installation.
Physical compatibility remains to be validated on the user's panel.

## Features

- Stable existing door, actuator, camera and preview entity identities.
- Actuator module/output encoding; bounded compatibility and shared CTP control.
- Optional matched panel transactions: **accepted / refused / uncertain**.
- Shared-channel peer/TAP operations without a second TCP registration.
- Ring-only doorbell events, separate activity events and per-caller rings.
- Video, two-way audio, answer/hang-up, gain and quality controls, 6741W/6701W profiles.
- WebRTC answer-station card and HA's native microphone capability.
- Existing visible-only privacy previews, better ring snapshots, shared-panel mode.
- Locks, connectivity, ring counters/timestamps and control-result sensors.
- Optional calibrated multi-entrance selection and guarded entrance opening.
- Dedicated device-user provisioning, configurable password, DHCP discovery,
  reauthentication, IP reconfiguration and redacted diagnostics.
- Renewed registration, frame-derived ACKs, viewer teardown and bounded I/O.

Migrated entries retain `comelit_intercom`, their credentials and unique IDs.
They start with `legacy` door control and video-on-ring disabled. Enable the
new features separately through Configure and the device switches.

`legacy` uses the proven dedicated door connection. `auto` retains the
compatibility path and in-call control. `standalone` ends media before that
strike. `transaction` uses a new CTP connection inside the shared CTPP channel.
Configured peer actions select shared transactions automatically.

A matching RELEASE cause 0 establishes panel acceptance. Socket writes or an
ACK alone do not. Commands with uncertain delivery are never automatically
sent again. Mechanical latch position is unknown without a physical sensor.

## Development

```sh
python3.14 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q
.venv/bin/ruff check custom_components/comelit_intercom
.venv/bin/ruff format --check custom_components/comelit_intercom tests
.venv/bin/mypy custom_components/comelit_intercom
node --test tests/test_doorbell_card.cjs
python3 scripts/package_hacs_release.py --output dist/comelit_intercom.zip
```

See the [source/feature matrix](docs/beta_feature_matrix.md),
[protocol reference](docs/PROTOCOL.md), [MT-6741W findings](docs/MT6741W.md),
and [third-party notices](THIRD_PARTY_NOTICES.md).

Independent of Comelit Group. ICONA intercoms differ from the official
Home Assistant SimpleHome/Vedo integration.

Optional native-entrance cameras, finite HA-media clips, answered-call Assist and expiring visitor-access modes are documented in [the beta test guide](docs/beta_testing.md#optional-features-in-b7). New automatic features remain off by default. The observed 90-second source-audio cutoff remains under investigation.
