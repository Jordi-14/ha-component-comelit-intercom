# Test Comelit Intercom 2.0.0b19

Requires **Home Assistant 2026.12.2+** with HA's go2rtc, stream and FFmpeg
components. HACS/Marketplace installs the integration ZIP; restart HA and
refresh browsers after updating. This beta does not migrate old integration
versions or preserve obsolete implementation modes.

All capabilities are part of the integration. Configure contains hardware and
behavior settings, rather than a choice of old/new implementations. Lock/button
identities use hardware addresses/module/output; discovery reordering cannot
retarget a lock. Old beta registry entries can be removed from a development HA
once its dashboard/automations refer to the current entities.

## Setup and controls

| Control | Behavior |
|---|---|
| Device password / dedicated token | Leave token empty to manage this HA instance's own device user. Retries reuse it; partial provisioning resumes its slot. A supplied token bypasses provisioning. No phone token is selected automatically. |
| Door button / lock Open or Unlock | One matched CTP transaction, for the explicit target/module/output. During an unanswered native ring, the receiver answers before releasing an entrance door. An unrelated actuator does not answer the visitor. Accepted/refused/uncertain are protocol outcomes; physical lock state stays unknown. |
| Start video | A deliberate manual view, using a known entrance address. A missing address fails clearly; it never guesses our own apartment as a destination. |
| Stop video | Cancels pending media work, disarms visitor access and releases this HA call. |
| Answer | Answers the real pending native call. A pending ring takes priority over an existing manual view. |
| Native entrance cameras | Created for distinct discovered ViP addresses. Another target reports busy until the active call is stopped. These differ from physical selector slots behind one address. |
| Automatic still previews / interval | Visible-card preview policy. A positive interval requests short video-only stills; zero displays live video. Disabled/hidden cards and hidden tabs stop scheduled work. |
| Video on ring | Chooses whether a real native ring automatically starts passive video. Other receivers keep ringing until Answer. |
| Shared panel mode | Suppresses unattended calls and automatic ring video. Idle image polling uses cache outside its post-ring window; HA's owned WebRTC view remains available. |
| Protocol profile | Actual hardware format: 6741W or 6701W. The standard 6741W manual flow sends no selector ZERO. |
| Quality / microphone gain | Requested resolution and phone-to-entrance amplification. `native` uses the panel's captured manual/ring sizes; high requests 1024x608. Actual received dimensions are reported separately. |
| Shared selector topology / labels / subaddress | Configure only when that hardware exists. References identify the actual camera; a remembered label alone cannot authorize an automatic opening. |
| External incoming-call sensor | Select an independent physical binary sensor. Only OFF → ON is a hint. It gives native signaling a grace interval, then repairs idle registration once. It never simulates a ring or starts a fallback manual call. |

## Intercom console

For ring previews, actionable phone notifications and the mobile console, see
[Answer from your phone](phone_notifications.md).

Use `custom:comelit-doorbell-card`. This card stays idle until an explicit View,
Talk or Answer action; a ring only changes its status. It never requests idle
camera thumbnails or captures your microphone while waiting/viewing.

```yaml
type: custom:comelit-doorbell-card
camera_entity: camera.comelit_intercom_live_feed
doorbell_entity: event.comelit_intercom_doorbell
start_entity: button.comelit_intercom_start_video_feed
answer_entity: button.comelit_intercom_answer_doorbell
stop_entity: button.comelit_intercom_stop_video_feed
image_entity: image.comelit_intercom_last_ring_snapshot
# HTTPS URL of this console, for app contexts without browser microphone access:
# secure_url: https://your-home-assistant.example/intercom/phone
# Specify this when several Comelit entries are installed:
# config_entry_id: your_entry_id
doors:
  - name: Exterior door
    entity: lock.your_verified_exterior_lock
  - name: Interior door
    entity: lock.your_verified_interior_lock
```

Map door entities using a physically verified test. The card does not infer a
physical door from discovery order. View during a real ring keeps it unanswered.
Talk works without a ring. The microphone is acquired only after the device
accepts Talk/Answer; HTTPS and browser permission are required to transmit.
Entrance sound controls browser playback independently from your microphone.
End closes both media and microphone capture. Device hangup does the same locally
without sending a second Stop that could interfere with a subsequent ring.

Connection details read **source RTP ages**, not a go2rtc silence track. They do
not start media. Reset deliberately ends the session and rebuilds registration,
without opening a door or making another call.

### At-home regression sequence

1. Reload the browser after the update. Open the console: idle, no microphone
   indicator, and the ring listener ready.
2. Without ringing, View. Confirm video and entrance sound; your browser must
   not request microphone permission. Stop.
3. Without ringing, Talk. Grant permission and verify speech in both directions.
   Toggle your microphone and entrance sound separately; each must affect only
   its own direction. End and verify the browser microphone indicator clears.
4. Ring, View without answering, then Answer. Verify sound in both directions.
5. Keep a real call running past two minutes. If the panel sends RELEASE, the
   console must show Ended, stop its microphone and return the ring listener to
   ready. The 2026-12-19 capture ended about 95 seconds after Answer; this beta
   handles that end but does not claim to remove a device-imposed call limit.
6. Ring and Answer again **without refreshing**, then repeat twice. No manual
   Start/Stop workaround should be needed to restore ring reception.
7. Watch the correct physical doors and press each labelled control once during
   idle and once during an answered call. A panel refusal is reported, not
   retried or presented as a verified physical opening.
8. Reset once, then ring again. Confirm the listener and notification recover.

## Remote media checks

1. Open a view, close it, reopen it and close during startup. Stop must win over
   late negotiation/completion callbacks.
2. Open two viewers. Closing the first preserves the second; closing the last
   releases a viewer-owned call after its grace period.
3. Request a still while another viewer/stream consumer joins. The snapshot
   must transfer the call rather than hang it up. A still alone must return idle.
4. Check hidden/removed cards and hidden tabs. Late still/live-helper results
   must not reactivate media. Ordinary HA state updates must not discard a valid
   capture already in flight.
5. Measure **source** audio freshness while a call is active. A matched device
   RELEASE ends incoming and manual calls, clears microphone capture and restores
   the ring listener. RTSP/WebRTC can deliver generated silence after source
   audio stops; a connected player alone does not establish source continuity.

The tested 6741W audio reopening interval is 20 seconds after a manual audio
call. Real ring reception continues during that interval and takes priority
over a new manual call. The console shows the connection attempt while it waits.
A device-ended call is terminal: Talk or View deliberately starts another one.
The 2026-12-19 capture ended about 95 seconds after Answer; this is a device
RELEASE, not a local browser Stop. Immediate inline re-dial had restored video
without restoring source audio. The final implementation honors that hangup.

An entrance control during an owned native call uses DATA on that call's
connection. A conflicting manual view is ended before a standalone control,
so opening a door can end that manual conversation; use Talk again afterwards.
Actuators retain their own addressed transactions and original module/output;
a conflicting call is ended first. A matching protocol acknowledgment does not
prove a mechanical latch position.
No acknowledgment produces an explicit uncertain outcome and no automatic retry.

## Clips

An explicit action is available without enabling a feature first:

```yaml
action: comelit_intercom.record_clip
data:
  duration: 5
  audio: false
```

Find the MP4 in **Media → Local media → comelit_intercom**. The response includes
its `media_content_id`, actual video `duration` and `audio_included`. Clips are
1–120 seconds, one recorder per integration. Recording policy can also request
a finite passive clip on a native ring; it does not answer the visitor. Shared
panel mode still suppresses unattended native calls.

The timer starts when a usable H.264 keyframe is present. A temporary MPEG-TS
capture tolerates late video headers; a second remux trims/rebases the MP4 while
copying H.264 and captured AAC. Startup latency is additional and no longer
shortens the saved interval. A call ending early can leave a shorter valid clip.
An advertised audio track without fresh source packets falls back to video-only.
Cancellation/invalid captures remove intermediate files.

The recorder preserves live viewers and releases only an unwatched
consumer-owned session. Closing a viewer does not interrupt an active clip.
Files stay in authenticated HA media storage, not public `www`. Retention is
seven days and at most 50 owned clips; other files are left alone. There is no
pre-roll. The local timing regression uses synthetic RTSP video with a deliberately
late first keyframe, in video-only and AAC variants.

## Assist

Entrance Assist is a standard entity. Use HA's `assist_satellite.announce` or
`assist_satellite.start_conversation` action inside an already answered native
ring. There is no feature-enable checkbox. The service uses your HA pipeline and
voice; a cloud pipeline processes visitor audio through that provider when the
action is explicitly started.

The satellite never places or answers a call or opens a door itself. Browser
microphone audio takes precedence; digital mute frames do not block playback.
Speech sent for one call cannot be played into a replacement call. Announcements
are bounded to 60 seconds; conversations to 120 seconds/10 turns. On-site testing
must confirm intelligible speech and interruption behavior.

Browser microphone capture needs HTTPS/a secure browser context and permission.
HTTP camera viewing can remain receive-only. Microphone mute state and source
packet counters are distinct from acoustic speech acceptance.

## Visitor access and physical controls

Physically verify each target/output first. To arm one configured entrance door
for the next matching native ring:

```yaml
action: comelit_intercom.set_visitor_access
data:
  mode: next_visitor
  door_id: 0 # replace with the tested ID from integration diagnostics
  minutes: 5
```

The source defaults to the primary native entrance; specify `entrance_address`
for another discovered address. `doctor` handles each distinct matching ring
until expiry (maximum 120 minutes). `next_visitor` is consumed before dispatch,
including uncertain results. There is no separate enable flag or strategy setting.
Actuators/shared selector routes are excluded from automatic access.

`mode: off` or explicit Stop cancels queued work and disarms the policy. Normal
call endings cancel that call's pending work while retaining doctor mode until
expiry. Reload starts disarmed. Commands already dispatched cannot be undone and
are never automatically retried because their result is uncertain.

On-site sequence:

1. Observe each latch/actuator and issue one release, then repeat consecutive
   operations. Compare the correct physical target with Control result.
2. Ring physically; verify events, ringing state, ring history, passive video
   and snapshot. Answer elsewhere and ring again after a long idle period.
3. Verify both speech directions, mute/unmute, manual/ringing calls and renewal.
4. Configure/calibrate shared selectors only when present. `probe_selector`
   moves the selector, reports phase/results and cancels before another call
   after Stop or a real ring. Automatic opening never trusts an unknown route.
5. Test recording and Assist with a visitor, then deliberately arm access only
   after the selected door/source have been verified.

Remote software/media checks do not establish latch movement, real ring
acceptance, selector routing or intelligible speech.

## Diagnostics and rollback

Diagnostics report matched control outcomes, real source media freshness,
received dimensions, RTP loss/duplicate/reorder statistics, bounded CTP metadata,
registration health, clip timing and selector progress. Media payloads and
credential-bearing raw configuration are not logged.

Keep a full HA backup and the known-good beta release. To revert development
code, choose that earlier prerelease in HACS and restart. Beta entity/settings
changes may require updating the development dashboard or recreating a config
entry; there is no product compatibility/migration layer.
