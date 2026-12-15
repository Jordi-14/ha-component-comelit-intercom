# Comelit Intercom

Local ICONA Bridge integration for **Home Assistant 2026.12.2+**.
Development branch: `beta/full-intercom-v2`, prerelease **2.0.0b8**.

This beta is the starting point for the integration. It has one control path,
one supported HA API baseline and a standard capability set. There are no
legacy door strategies, protocol experiment switches or feature-enable gates.
Older integrations/configuration versions are not migrated.

## Standard capabilities

- Doors and actuators use bounded CTP transactions on the shared registration.
  Results distinguish **accepted, refused and uncertain**. An ACK alone is not
  acceptance; uncertain writes are never automatically repeated. Lock position
  stays unknown because the intercom has no physical contact sensor.
- Native entrance cameras are discovered automatically. Multiple viewers share
  one call; another entrance cannot take over that call. Snapshots request video
  only, and viewers can upgrade the same session to audio.
- Two-way WebRTC audio, answer/stop controls, quality/gain settings, ring events,
  last-ring images, connectivity, ring history and payload-free diagnostics.
- Finite MP4 clips in HA Media, with H.264 stream copy, AAC when source audio is
  available, first-keyframe timing and bounded retention/cleanup.
- Entrance Assist is always available for announcements and bounded conversations
  inside an already answered native ring. It uses HA's configured voice pipeline
  and yields to audible browser microphone input. It never dials or answers a
  visitor by itself.
- Expiring next-visitor/doctor actions use the same control path. They require a
  deliberate arm action with a tested door and native source. They start disarmed;
  Disarm/explicit Stop cancels queued work. Normal call endings retain doctor
  policy until its expiry. Actuators and unverified shared selector routes are
  excluded from automatic access.
- Hardware-specific 6741W/6701W answer formats, calibrated shared selectors and
  external physical ring-sensor recovery remain explicit hardware configuration.

Recording policy, preview privacy, automatic video-on-ring and shared-panel
behavior are normal user settings. Making a capability standard does not start
recording, run a voice conversation or open a door without the corresponding
action/policy.

## Setup

Install the prerelease through HACS/Marketplace and restart HA. The integration
uses HA's go2rtc and media stack; configure go2rtc in HA on installations where
it is not already provided. A missing backend is reported during setup.

Provide a dedicated-user token, or leave it empty and supply the device web
password. Password setup creates a device user named for this HA instance;
retries reuse that user or resume its unfinished activation. Existing phone
users are not selected from a backup or overwritten. Authentication changes and
IP reconfiguration retain the config entry's identity. Lock/button identities
follow their hardware target rather than address-book order.

Read the [test guide](docs/beta_testing.md). This is still a hardware beta:
physical controls and intelligible speech need on-site acceptance. The observed
source-audio cutoff near 90 seconds is not consistently resolved; one controlled
bidirectional run exceeded 185 seconds, while other cases failed.

## Development

Use Python 3.14, FFmpeg and the current HA dependencies in `requirements-dev.txt`.

```sh
python3.14 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q
.venv/bin/ruff check custom_components/comelit_intercom
.venv/bin/ruff format --check custom_components/comelit_intercom tests
.venv/bin/mypy custom_components/comelit_intercom
node --test tests/test_doorbell_card.cjs tests/test_preview_card.cjs
python scripts/package_hacs_release.py --output dist/comelit_intercom.zip
```

See the [architecture](docs/ARCHITECTURE.md), [capability matrix](docs/beta_feature_matrix.md),
[protocol reference](docs/PROTOCOL.md), [hardware findings](docs/MT6741W.md),
and [third-party notices](THIRD_PARTY_NOTICES.md).

Independent of Comelit Group. ICONA intercoms use a different local protocol
from Home Assistant's SimpleHome/Vedo integration.
