# Changelog

## 2.0.0b18

- Support an entry-scoped TLS TURN relay with short-lived coturn REST credentials. The shared secret remains on HA and is never included in the camera client configuration.
- Add validated relay URL and password-style secret fields, preserve an existing secret when the field is left blank, and redact relay secrets from diagnostics.
- Preserve HA's global ICE configuration alongside the entry's relay for both browser and Companion microphone peers.

## 2.0.0b17

- Forward HA's current STUN/TURN configuration to every go2rtc video and native-microphone peer, matching HA's built-in provider. The previous raw SDP offer left the managed media server without ICE servers and could fail outside Wi-Fi.
- Use go2rtc's structured offer/answer protocol while retaining trickle candidates. Relay credentials remain private and are refreshed from HA for each peer.

## 2.0.0b16

- Keep phone notification navigation inside the Companion app with relative dashboard paths.
- Use the app's advertised native microphone stream on internal HTTP connections; retain browser capture on HTTPS. Mute, unmute, End, interruption and delayed permission results manage the correct app session independently of video.
- Require a microphone-only peer to reuse an active audio-ready conversation. A late phone microphone offer cannot start a new intercom call after End or attach to a replacement during setup.
- Scope notification Dismiss to its configured phone as well as its intercom.

## 2.0.0b15

- Add a responsive phone console with fresh ring preview, accessible icon controls, independent audio mutes and separate door buttons. Repeated taps cannot duplicate an in-flight door command.
- Add a reusable phone-notification blueprint: current-ring image, Answer and local Dismiss. An unavailable preview falls back to text; a newer ring supersedes an older pending notification.
- Scope notification Answer links to their entry and current invitation, validate against server ring health and consume once. Expired alerts never fall back to manual calling.
- Offer HTTPS when browser microphone access is unavailable and stop microphone capture when the console goes into the background.

## 2.0.0b14

- Acknowledge pending call-setup DATA during Answer before waiting for the panel's audio response. Previously a direct Answer could discard setup retransmissions and deadlock the incoming audio handshake.
- Keep audio stopped and the call unaccepted when the answer deadline expires; a second Answer must still receive a genuine panel response.
- Cover the live failure sequence with the real signaling monitor and a fake panel that withholds audio acceptance until setup is acknowledged.

## 2.0.0b13

- Show live ring events independently of the browser clock; use server-monotonic invitation age to recover an active ring on page load and clear expired ringing state.
- Preserve locally dismissed invitations and protect ring display from health responses started during another action.

## 2.0.0b12

- Keep the established call peer separate from the physical door target in native control packets and acknowledgment matching.
- Keep actuator commands in their addressed transactions with their original module/output, ending a conflicting view first.
- Prefer the current invitation when another native call is ending, and yield a reused manual-call connection id to a new ring without sending FIN.

## 2.0.0b11

- Honor matched device RELEASE/FIN for incoming and manual calls, notify once, acknowledge with the correct connection role and clean up even when the ACK cannot be sent.
- Keep ring reception active during the manual-call reopening interval and adopt a ring arriving during startup instead of placing a competing call.
- Send native-call door control on the current call connection; release a conflicting manual view before a separate door transaction. Report matched acknowledgments, refusals and uncertain delivery without replay.
- Retire decided outcomes so a late idle frame cannot mark an answered short call as missed or duplicate a missed-call event.
- Skip the first still of a new media session, which can be a cached picture from the preceding call.
- Serialize release uploads and retain an identical existing ZIP.
- Remove the ineffective audio-channel renewal experiment; an explicit device hangup ends the conversation and restores standby.

## 2.0.0b10

- Open a fresh audio receive channel on call renewal, update its UDP handle and replace its TCP reader while preserving the watched video channel.
- Surface stalled source audio in the console and mute conversation transmission until the user ends or resets it.
- Add channel-renewal and stalled-audio regressions.

## 2.0.0b9

- Replace the answer station with a large intercom console: live view, on-demand Talk/Answer, End, independent microphone/playback mute and explicitly mapped door controls.
- Show real source video/audio freshness and call duration; add a deliberate connection reset action.
- Stop microphone capture and clear stale answered state when a call ends; accept the next ring without a browser refresh.
- Remove idle thumbnail requests and bound failed signaling retries to prevent recovery storms.
- Acknowledge device RELEASE once, avoid a second hangup against closed media, block RTSP reconnects during teardown and restore the ring listener under the lifecycle lock.
- Preserve an incoming ring when View is pressed; report a rejected audio connection rather than displaying a successful answer.
- Device-initiated call duration limits and panel control refusals remain visible outcomes; no automatic recall or door-command replay is attempted.

## 2.0.0b5

- Exclude call RELEASE/refusal packets from door-opened events.
- Enable voice and re-offer the correct audio RTPC handle on initial setup and renewal; add an Audio recovery switch for controlled comparisons.
- Validate RTP CSRC, extension and padding fields; track audio freshness, loss and routing discards.
- Add bounded protocol traces, renewal counters and PUSH-probe timing to diagnostics.
- Preserve the independent ACK byte when CTP sequence numbers wrap; mark the first outgoing RTP audio packet.
- Bound repeated automatic media recovery and ignore stale completion callbacks.

## 2.0.0b4

- Transfer calls started by a native player thumbnail to its live viewers, so closing the last viewer releases the intercom.
- Preserve an incoming ring that takes over while a thumbnail is being captured.

## 2.0.0b3

- Retain watched active calls across the 120-second watchdog instead of destroying their media transport.
- Preserve the unanswered inbound-call deadline and release unattended calls through the normal hangup sequence.
- Avoid cancelling a timeout task from its own cleanup.

## 2.0.0b2

- Keep the camera-selector ZERO acknowledgement out of ordinary 6741W manual viewing, following the captured audio sequence.
- Retain the acknowledgement for 6701W and explicit selector/priming sessions.
- Add loopback wire regressions for both profiles and selector sessions.

## 2.0.0b1

- Consolidate the maintained intercom core, 6741W media work and verified multi-entrance routing.
- Add ring-only events, activity/per-caller events, locks, sensors, snapshots, answer station and two-way audio.
- Preserve existing config entries, device/camera/door identities and privacy preview controls.
- Add optional shared-panel mode, dedicated users, quality/gain and answer profiles.
- Correct actuator module/output fields and add matched shared-channel CTP outcomes with no uncertain retry.
- Require HA 2026.12.2 and Python 3.14; refresh tests, CI, packaging and rollback instructions.

## 1.4.3

- Publish the tested camera and transport changes on the main branch.

## 1.4.2

- Serialize reconnects and ignore stale disconnect callbacks so concurrent
  refreshes cannot evict each other's ICONA connection.
- Give the proven legacy door sequence exclusive ownership of single-client
  panels, then always restore push notifications and the persistent transport.
- Resume an active live camera view after door control without racing viewer
  closure, integration shutdown, or another video negotiation.
- Prevent in-flight reconnect and door tasks from recreating sockets, VIP
  listeners, or keepalives after the config entry unloads.
- Preserve the local door-open event when the command succeeds but transport
  restoration fails, while still reporting the restoration problem.
- Treat ordinary socket loss and known protocol cleanup/retransmit traffic as
  expected diagnostics while retaining warnings for notification renewals.
- Add regression coverage for concurrent reconnects, stale callbacks, door
  success and failure, shutdown races, live-video recovery, and socket loss.

## 1.4.1

- Remove the play-button overlay from still previews for an unobstructed image.
- Show only the local capture time in the top-left corner.
- Preserve the last capture time while refreshing, temporarily unavailable, or
  disabled instead of replacing it with status text.

## 1.4.0

- Keep the integration camera-focused: doorbell rings no longer answer or
  control video sessions, and no call or audio controls are exposed.
- Track simultaneous WebRTC viewers independently so closing one card cannot
  stop another viewer's feed.
- Fix stale dashboard tasks that could start live video after previews were
  disabled or the card was hidden.
- Restore pre-camera door entity identities and migrate the short-lived v1.3
  beta IDs without changing entity IDs.
- Accept singleton door and actuator address books returned by older firmware.
- Add stable device identification, a configurable protocol port,
  reauthentication, and IP-address reconfiguration.
- Use Home Assistant config-entry runtime data and create the camera even when
  the device exposes no door controls.
- Harden automatic token extraction against oversized downloads and archive
  expansion.
- Align dependencies, typing, tests, and CI with Home Assistant 2026.5 and
  Python 3.14.

## 1.3.0

- Add an `Automatic still previews` switch, disabled by default.
- Add a 0–180 minute `Still preview interval` setting in 0.5-minute steps.
- Add a privacy-aware dashboard card that only refreshes while visible.
- Treat an interval of 0 as live video while the card is visible.
- Show the local capture time on every still and open live video when clicked.
- Preserve the released 1.2.0 camera, door, and media-session architecture.
