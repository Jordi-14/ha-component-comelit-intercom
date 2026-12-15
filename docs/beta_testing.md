# Test Comelit Intercom 2.0.0b8

Requires **Home Assistant 2026.12.2+**. Test one group at a time and record the
physical result separately from protocol acceptance. Automated tests use fake
panels. Remote media checks are documented separately from physical acceptance.

## Install and retain a rollback

1. Make a full HA backup in **Settings → System → Backups**.
2. Save the current `config/custom_components/comelit_intercom` folder outside
   `custom_components` so it cannot load as a duplicate integration.
3. Extract the built `dist/comelit_intercom.zip` into a fresh
   `config/custom_components/comelit_intercom` directory. Its `manifest.json`
   belongs directly inside that directory. Replace the whole old folder.
   For a GitHub branch ZIP, copy only `custom_components/comelit_intercom`.
4. Restart HA, then hard-refresh browsers. Keep the existing config entry;
   deleting/re-adding it defeats the upgrade test. Confirm existing camera,
   door buttons and preview settings retain their entity IDs.
5. Check the HA log for setup errors. New Stop/Start/Answer controls and sensors
   appear on the device page. Enable any controls that an earlier installation
   had disabled in the entity registry.

The branch does not alter `main` or your running HA by itself. A branch ZIP or
local integration ZIP can be installed manually. Marketplace/HACS version
selection needs a published GitHub prerelease; branch creation alone does not
publish one.

## Test sequence

| Test | Procedure and expected result |
|---|---|
| Existing controls | Keep migrated `legacy` mode. With someone observing, press each door/actuator button once, then twice more. Verify the correct physical control and consecutive operation. |
| CTP transactions | Choose `transaction` in Configure. Repeat each control. **Control result** shows target, module, output, dispatched, cause and detail. Only a matched RELEASE confirms acceptance/refusal. ACK-only or missing actuator completion remains uncertain. |
| During a call | Test release during a ring and while viewing. Confirm the right door, no duplicate strike, continuing ring notifications and phone-app operation afterward. `auto` and `standalone` offer the compatibility alternatives. |
| Video lifecycle | Open/close/reopen, then close immediately during startup. Test two viewers: closing one must keep the other running; closing the last should release the call after its grace period. |
| Privacy previews | Test previews disabled, a positive interval, and interval 0. Hidden/removed cards and hidden tabs must cancel scheduled work. Turning previews off preserves the previous still. |
| Ring events | Ring physically: Doorbell, Ringing, Last ring and Ring count update. Door releases must not chime the ring-only Doorbell entity. Other reports use Intercom activity. |
| Ring snapshots | Enable **Video on ring**. Other receivers keep ringing until Answer. Check the last-ring image after the initial sampling window. Answer elsewhere, then ring again; repeat after an hour idle to test renewal. |
| Speech | Use HTTPS and grant microphone access. Answer a ring with the card below; verify intelligible sound in both directions. Test mute/unmute, door release, hang-up, a manual view, and conversation across renewal. Packet counters alone do not prove audible audio. |
| Shared panel | Enable Shared panel mode. Idle image polling should use cache outside the two-minute post-ring window; automatic ring video is suppressed. HA WebRTC works; non-owned HomeKit/HLS requests get no stream. Confirm the panel becomes free and other receivers operate. Existing sessions finish under their ownership rules. |
| Reconnect | Disable/re-enable the integration or recover from a normal network interruption, then press a control. Recovery happens before dispatch; an uncertain write must not trigger a retry. |

When a result is uncertain, observe the latch before another manual press.
Compatibility modes report uncertainty after successful writes too, because
they have no matched completion. Panel acceptance does not prove mechanical
position; lock entities therefore report unknown physical state.

Choose the **6741W** protocol profile for its captured answer format; use
**6701W** for the longer SETUP_ACK. Configure also exposes quality and microphone
gain. The 6741W path retains its documented 20-second interval after a manual
audio call. Requested resolution can differ from measured received resolution.
See [device findings](MT6741W.md).

Use your actual entity IDs in these cards:

```yaml
type: custom:comelit-intercom-card
camera_entity: camera.YOUR_EXISTING_CAMERA
preview_switch: switch.YOUR_AUTOMATIC_STILL_PREVIEWS
preview_interval: number.YOUR_STILL_PREVIEW_INTERVAL
```

```yaml
type: custom:comelit-doorbell-card
doorbell_entity: event.YOUR_DOORBELL
camera_entity: camera.YOUR_EXISTING_CAMERA
answer_entity: button.YOUR_ANSWER_DOORBELL
stop_entity: button.YOUR_STOP_VIDEO_FEED
door_entity: button.YOUR_DOOR_BUTTON
```

Browser microphone capture requires HTTPS. Test the answer-station path before
HA's native camera microphone; panel audio still needs Answer negotiation.

Event entity state is a timestamp, not `ring`. Example automation:

```yaml
triggers:
  - trigger: state
    entity_id: event.YOUR_DOORBELL
conditions:
  - condition: template
    value_template: >-
      {{ trigger.to_state is not none and
         trigger.to_state.attributes.get('event_type') == 'ring' }}
actions:
  - action: notify.mobile_app_YOUR_PHONE
    data:
      message: Someone rang the doorbell
```

## Optional identity and multi-entrance tests

Dedicated-user provisioning is available in new setup and changes the device
user table; it needs the web password and a free slot. Keep your existing entry
for the first upgrade test. Test provisioning, reauthentication and Reconfigure
separately afterward.

Enable multi-entrance only for a panel with a camera/door selector. Two
independent actuator/door buttons do not imply that topology. Configure labels,
physically identify each live view, and call `comelit_intercom.calibrate_camera`
with its exact label. Test in different light, then call
`comelit_intercom.open_entrance` with `verify: true`. Ambiguous routes must not
be treated as proof. `verify: false` is explicitly unverified direct routing
for supervised experiments. `probe_selector` changes camera selection without
issuing a door strike.

## Diagnostics and rollback

Download diagnostics while the problem is occurring; retain the HA log time,
profile, control result, media counters and your physical observation.

To roll back, restore the saved component folder, restart HA and hard-refresh
browsers. Existing unique IDs are retained. If the config entry or frontend
state still prevents rollback, restore the full HA backup from before the beta.
Keep that backup until physical testing is complete.

## Audio recovery and media diagnostics (b5)

The **Audio recovery** configuration switch selects the voice-on/audio re-offer sequence for new manual calls. Leave it on for normal beta testing. To compare behavior, stop the call, change the switch, then open a fresh view. Changing it does not rewrite an existing call. The same setting is in Configure.

During a long view, download integration diagnostics before and after the boundary. `last_audio_packet_age_s`, `audio_rx_packets`, routing discard counts, per-channel receive/queue counts, `renewals` and `audio_enables` distinguish accepted audio from traffic waiting on another channel. The bounded `connection.protocol_trace` contains control metadata and media handles; it contains no credentials, addresses or audio/video payloads. PUSH probe timing is separate from call timing.

Automatic full-session recovery is bounded to three attempts in five minutes; an explicit new manual start resets that budget. A stopped/stale session cannot restart a replacement session. Quiet audio alone is not treated as permission to place a fresh call.

## b6 call isolation and external ring hints

Late packets from a retired call are acknowledged on their own connection.
Release acknowledgments use the panel's received sequence. The captured
6741W current-call keepalive format is retained. These corrections are tested
with interleaved old/new call fixtures; audio continuity across the 90-second
lease still needs live verification and is not implied by codec negotiation.

Configure optionally accepts **External incoming-call sensor** (a separate
physical binary sensor). Leave it empty unless that hardware exists. A new ON
edge gives native signaling a grace interval, then repairs idle registration
once. It never simulates a ring or starts a manual camera call. During its
45-second pending window an unavailable native call is reported explicitly.
Native ringing or Stop clears the hint.

A native pending ring takes priority when Answer is pressed during a manual
view. A late RELEASE from an older session cannot hang up a replacement.

## Optional features in b7

All new automatic behaviors default off. Existing preview preferences and primary
camera IDs are retained. The Configure form exposes these options:

| Option/control | Behavior and test |
|---|---|
| Separate native entrance cameras | Creates additional cameras only for distinct ViP addresses discovered in the entrance address book. The original camera keeps its ID. One physical call can serve one target; another target reports busy until Stop. This does not replace the camera selector on a shared entrance address. Test additional targets on-site. |
| External incoming-call sensor | Select an independent physical binary sensor. Only an actual OFF → ON transition is a recovery hint; initial/unknown/unavailable → ON does nothing. It refreshes idle registration once and waits for real native signaling. It cannot create a fake ring or call. |
| Record on ring | Starts passive native video and records a finite clip, without Answer. Shared panel mode still suppresses automatic calls. Default 15 seconds, range 1–120. Test with a real ring on-site. |
| Record audio | Adds AAC only when entrance audio is available. Passive ringing may have no source audio. Off by default. |
| Enable Assist | Adds Entrance Assist. It can announce or start a bounded conversation only inside an already answered native ring. It never dials, answers or opens a door itself. Use the existing HA Assist pipeline and voice; a cloud pipeline will process visitor audio through that provider when explicitly started. Browser microphone input interrupts announcement playback. Validate speech on-site. |
| Allow automatic opening | Merely permits the separate, explicitly armed service below. It does not arm anything. Modes start disarmed after every reload and expire. Shared selector routes and actuators are excluded. Never enable this during unattended remote testing. |
| Frame acknowledgments (experimental) | Opt-in comparison of frame-derived ACKs for empty DATA keepalives. Stop, change the switch, start a new view and inspect source-audio freshness past 90/180 seconds. This is separate from Audio recovery and is not yet a proven fix. |

Snapshots now request video only. A viewer can upgrade that same call to audio
without opening another call. The normal 6741W path still sends no selector ZERO.
A preview-card HA state update no longer invalidates a still already in flight;
hiding/removing the card or hiding its tab still aborts it and rejects late results.

Record an explicit, finite video-only clip from Developer Tools → Actions:

```yaml
action: comelit_intercom.record_clip
data:
  duration: 5
  audio: false
```

The response contains a `media_content_id`. Open **Media → Local media →
comelit_intercom** to play the MP4. Files live under the first configured HA
media directory, not public `www`. Audio is AAC when requested; video is copied
without transcoding. One recording per integration is allowed. A failed or
cancelled recording deletes its partial file; a recording releases only a call
it started when no other viewer is using it. Owned clips are retained for seven
days, at most 50 files; other files in the folder are left alone. There is no
pre-roll. FFmpeg and a configured HA media directory are required.

Only after physical door acceptance, Configure automatic opening and choose
transaction control mode. To open one configured door for the next native ring:

```yaml
action: comelit_intercom.set_visitor_access
data:
  mode: next_visitor
  door_id: 0 # replace with the tested ID from integration diagnostics
  minutes: 5
```

`doctor` handles each distinct matching native ring until expiry (maximum 120 minutes). The source defaults to the primary entrance; specify `entrance_address` to match another discovered native entrance.
`next_visitor` is consumed before dispatch, including uncertain or failed results.
Neither mode retries an uncertain write. External ring hints and PUSH events do
not trigger it. `mode: off`, Stop video or an integration reload disarms it.
The control result remains the source of accepted/refused/uncertain status;
no mode claims the mechanical position of the lock.

Selector probing now reports its phase/results in diagnostics and cancels before
a new call if Stop or a real ring arrives during settling. It still moves the
selector and requires on-site testing. Automatic recovery and failed consumer
starts share bounded retries; a deliberately pressed Start resets the budget.
Idle TCP probes are skipped while real received traffic keeps the connection alive.

## b8 recording timing correction

The requested recording interval starts after the first written keyframe.
A temporary MPEG-TS capture tolerates late video headers. A second stream-copy remux trims to the requested media duration and removes
the startup timestamp offset. Startup latency is additional; it no longer
shortens the saved clip. AAC is copied from the capture stage into the final
MP4. A native call that ends early can leave a shorter valid clip; the action
response and diagnostics report its actual video duration and whether source audio was included. An advertised but inactive RTSP audio track falls back to video-only capture. Cancellation or an
invalid capture removes both capture and partial files. Viewer/stream ownership transfers to consumer-started calls, so closing the last viewer keeps a matching recording alive and releases the unwatched call after recording.

A local RTSP regression deliberately supplies undecodable interframes before a
late keyframe, then validates actual MP4 duration and zero origin for video-only
and AAC clips. Remote speech intelligibility remains an on-site check.
