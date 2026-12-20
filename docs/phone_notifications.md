# Answer from your phone

Use the Home Assistant Companion app with notifications enabled. The phone
console uses the same tested native-call signaling as the desktop console.

1. Enable **Video on ring** on the Comelit device. A real ring starts passive
   video and captures a fresh still; it does not answer or enable a microphone.
2. Put `custom:comelit-doorbell-card` on a phone dashboard. Configure the normal
   camera/event/button entities, the Comelit `config_entry_id`, the last-ring
   `image_entity`, and the two physically verified door entities. Set `secure_url`
   to the HTTPS URL of this dashboard.
3. Import [the phone notification blueprint](../blueprints/automation/comelit_intercom/phone_doorbell.yaml)
   and select the event, image, phone notify action, relative dashboard path
   (for example `/comelit-test/phone`) and entry. An absolute HTTPS notification
   link opens the browser, so keep the notification path relative.

The text alert is sent immediately. A fresh photo is added to the same tagged
notification as soon as it is ready, without a second sound. The preview update
is cancelled after Answer, Dismiss, expiry or a newer ring. Both alert styles
use text and a photo; no video attachment is sent. Choose Normal or Prominent
in each phone automation's blueprint inputs. Prominent uses iOS time-sensitive
priority and still respects the phone's configured permissions. Native CallKit
ringing is not available in the released Companion app.

The image uses HA's authenticated image proxy. No photo is written to a public
folder. iOS controls whether contents appear while locked; expand the alert
to inspect its picture and actions.

**Answer** opens the console and answers that specific live invitation. The
console checks HA's current event, entry and server-monotonic ring age before
answering. It consumes the link once. An expired alert never places a manual
call or captures the microphone. Grant microphone permission when prompted.
Tapping the notification body only opens the console; use Answer or Live view
there. On iOS, expand/long-press the notification to see its action buttons.

**Dismiss** clears that phone alert, without rejecting the visitor for other
stations. The console's **Dismiss here** has the same local-only meaning.

**Mute my mic** changes what the visitor hears. **Mute entrance sound** changes
what you hear. Each has an independent icon and state. The door buttons retain
their configured physical mappings and suppress repeated taps while a command
is pending. Protocol acceptance does not measure a door's physical position.

Secure browsers capture the microphone directly. On an internal HTTP address,
the console uses the Companion app's advertised native microphone support, the
same `webrtc/stream/start` interface used by HA's camera dialog. Permission is
requested by the app. Muting stops that app stream; unmuting starts it again
while the console's video and entrance sound remain independent. End and
backgrounding stop both microphone and the console's owned conversation. A
delayed microphone-only offer can only attach to an existing audio-ready call;
it cannot dial a new call after End.

If the app does not advertise native microphone support and browser capture is
also unavailable, **Open secure intercom** is an explicit fallback. Updating the
Companion app or using HTTPS inside it provides microphone access. No browser
navigation occurs automatically.

## Test on the phone

Close other intercom viewers. Ring once with the phone locked. Check that the
notification shows the new visitor picture, expand it, then choose Answer.
Allow the microphone, verify speech both ways, toggle each mute separately,
and End. Repeat without refreshing. Ring once more and choose Dismiss: the
alert should clear and other receivers should remain able to answer. Open an
old notification later: it must not start a conversation.

iOS controls notification layout and may hide its contents until the phone is
unlocked. Photo display, app navigation and microphone permission need a real
phone test; API acceptance alone does not establish those outcomes.

## Mobile data and remote media

The HA app connection and the WebRTC media connection are separate. A reachable
dashboard does not establish that video or voice can cross the two networks.
The integration forwards HA's current ICE servers to both the client and the
go2rtc server, including short-lived TURN credentials when HA supplies them.
It does not open router ports automatically.

Test Live view and Talk with Wi-Fi off, then repeat a real ring and Answer.
An ICE failure means media could not find a path. STUN can establish a direct
path on many networks; restrictive carrier/home NAT may require a TURN relay.
Use HA's standard WebRTC configuration or its configured Home Assistant Link
relay for that case. Do not expose the go2rtc debug API for remote media.


### Entry-scoped authenticated TLS relay

For your own coturn relay, configure its TLS URL and shared secret in the
Comelit entry options. For example, `turns:relay.example:5349?transport=tcp`.
The secret must be a randomly generated value of at least 32 characters and
match coturn's TURN REST authentication setting. HA keeps it locally and issues
credentials valid for ten minutes to each browser/app peer. An empty secret
field preserves the saved secret; clearing the relay URL removes both values.
The integration still includes HA's global ICE servers.

The relay must have a trusted certificate for that hostname and enforce
authentication, resource limits and a peer allowlist. Keep its administration
private and isolate it from other LAN services. A dynamic public address needs
working dynamic DNS. A conventional public relay also needs an updater for
coturn's public/private address mapping; a private-peer relay restricted to HA
can keep that mapping private and avoid numeric WAN configuration. Certificate renewal and software security updates are part of running
the service. Verify actual relay media and a cellular call; a TLS handshake or
configuration check alone does not establish a working path.

## Multiple viewers and conversation ownership

Use the Comelit console for Talk and Answer. HA atomically reserves the call
for that authenticated device session before the device answer handshake.
Only that owner can transmit microphone audio or End the conversation. Other
consoles show an answered-elsewhere state and remain viewers; Close view does
not hang up the owner's call. This also distinguishes two devices signed into
the same HA account. Native app microphone offers must match the owner's app
authentication and device path; only one transmitting peer is admitted.

Rings during receive-only live view keep the video peer open and display an
incoming-call overlay. Answer still requires an explicit action. New rings
revoke old microphone consent. End, panel termination, failed answers and an
owner heartbeat missing for 30 seconds release ownership and queued speech.
Administrative Reset remains an explicit recovery action.

## Audio gain entities

The Comelit device has Microphone gain and Entrance audio gain number entities,
from -12 to +12 dB in half-dB steps. Zero preserves the original, negative values
attenuate and positive values amplify. Changes persist and apply during calls
without reloading the integration. They affect all clients of this entry;
per-device playback volume/mute remains separate. Entrance gain changes HA
playback, not the physical panel microphone or stored source recordings.
These entities are not automatically added to dashboards.

## Camera tile with a full control pop-up

A timestamped `custom:comelit-intercom-card` can open the same conversation
console in a native modal. On desktop it uses the available viewport height or width, fitting the video
to its actual decoded aspect ratio beside a compact control column. It fills
the viewport on phones. Aspect changes resize the presentation without restarting
the stream, cropping or stretching the picture. No additional frontend plugin is required.
The ordinary preview appearance and capture interval remain unchanged.

```yaml
type: custom:comelit-intercom-card
camera_entity: camera.your_intercom_live_feed
title: Entrance
popup:
  title: Videoporter
  path: /dashboard-all/seguretat
  hash: '#videoporter'
  config_entry_id: your_entry_id
  doorbell_entity: event.your_doorbell
  image_entity: image.your_last_ring_snapshot
  secure_url: https://your-ha.example/dashboard-all/seguretat#videoporter
  doors:
    - name: Exterior door
      entity: lock.your_exterior_door
    - name: Interior door
      entity: lock.your_interior_door
```

Set the phone blueprint's dashboard URL to the relative view path plus the hash,
for example `/dashboard-all/seguretat#videoporter`. Answer parameters are inserted
before the fragment. Tapping the notification body opens the controls; it starts
passive viewing only for a current pending ring. An expired Answer never falls
back to a manual call. Tapping the camera tile deliberately starts receive-only
viewing. The tile footer shows its title and a phone button. Pressing the phone
button opens the same controls and immediately requests Talk, or Answer for the
current incoming ring. Only these explicit call actions can request your
microphone. Reopening the URL never repeats the phone button action.

Closing with X, Escape, browser Back, navigation or hiding the tab stops local
media and releases only a conversation owned by that console. The console is
mounted only while open. Background preview captures pause while it is open.
The production screen contains the two independent mute controls and explicit
door actions, with no volume/gain sliders or connection-debug controls.
