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

The notification waits up to ten seconds for a picture from the current ring.
When a fresh picture is unavailable, it sends a text alert instead. The image
uses the authenticated image proxy. No photo is written to a public folder.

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
both working dynamic DNS and an updater for coturn's public/private address
mapping. Certificate renewal and software security updates are part of running
the service. Verify actual relay media and a cellular call; a TLS handshake or
configuration check alone does not establish a working path.
