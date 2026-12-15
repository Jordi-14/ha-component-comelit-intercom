"""DataUpdateCoordinator for the Comelit Local integration."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import time
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import aiohttp

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .auth import authenticate
from .call_audio import CallAudio
from .channels import ChannelType
from .client import IconaBridgeClient
from .config_reader import get_device_config
from .const import (
    CONF_APT_SUBADDRESS,
    CONF_CAMERA_LABEL_1,
    CONF_CAMERA_LABEL_2,
    CONF_ENABLE_NOTIFICATIONS,
    CONF_MICROPHONE_GAIN,
    CONF_VIDEO_QUALITY,
    DEFAULT_CAMERA_LABEL_1,
    DEFAULT_CAMERA_LABEL_2,
    DEFAULT_MICROPHONE_GAIN,
    DEFAULT_VIDEO_QUALITY,
    DOMAIN,
    GO2RTC_DOMAIN,
    GO2RTC_FALLBACK_URL,
    MICROPHONE_GAIN_PROFILES,
)
from .control import ControlResult, ControlStatus, execute_control
from .ctpp import _CTR_INCR_BOTH, ctpp_register, ctpp_reregister
from .door import open_door
from .exceptions import AuthenticationError, DoorOpenError, VideoCallError
from .incoming_recovery import IncomingRecovery
from .models import DeviceConfig, Door, PushEvent
from .push import register_push, send_push_keepalive
from .recording import ClipRecorder
from .route_identifier import (
    LEARN_DISTANCE,
    fingerprint,
    hamming,
    identify,
    is_usable_hash,
)
from .rtsp_server import LocalRtspServer
from .snapshot import capture_best_frame
from .video_call import VideoCallSession
from .vip_listener import VipEventListener
from .visitor_access import VisitorAccess

_LOGGER = logging.getLogger(__name__)

UPDATE_INTERVAL = timedelta(seconds=30)

# Retransmits of the same 0x18C0 ring carry the same ring_ts; a genuine new
# ring gets a fresh ts, so exact-key dedup never suppresses a real ring.
RING_DEDUP_WINDOW = 120.0
# A device 0x1840/0x0000 (idle) counts as a missed call only when it follows
# a ring this recently; otherwise it is video-teardown / CTPP-init tail.
MISSED_CALL_WINDOW = 45.0
# How long a viewer waits for a video start that is already in flight.  The
# device's own UDPM negotiation gives up after ~35 s.
VIDEO_START_WAIT = 45.0
# The device's call registration is a lease: re-send REGISTER in place this
# often while idle, and rebuild the whole connection once it is this old
# (registrations expire after ~1 h).  Same cadence as homebridge-comelit-doorbell,
# which keeps rings flowing on the same firmware.
LEASE_REFRESH_INTERVAL = 120.0
LEASE_RECYCLE_AFTER = 50 * 60.0
# The panel only releases a door during a ring for the receiver that answered
# it.  A door open during an unanswered ring answers first, opens in-call, and
# hangs up this long after (unless someone is watching the camera).
DOOR_RING_VIDEO_WAIT = 10.0
DOOR_ANSWER_HANGUP_DELAY = 5.0


def go2rtc_endpoint(hass: HomeAssistant) -> tuple[aiohttp.ClientSession, str]:
    """Return the aiohttp session and base URL for Home Assistant's go2rtc.

    HA's go2rtc integration stores its connection in ``hass.data["go2rtc"]``.
    On OS/Container installs that is the HA-managed server, which has no TCP
    API listener — only a Unix socket with generated credentials — so the
    session it publishes (socket connector + auth header) is the only way in.
    A user-configured ``go2rtc: url:`` is honoured the same way.
    """
    config = hass.data.get(GO2RTC_DOMAIN)
    if config is None:
        return async_get_clientsession(hass), GO2RTC_FALLBACK_URL
    return config.session, str(config.url).rstrip("/")


MANUAL_AUDIO_REOPEN_DELAY = 20.0  # MT-6741W live-tested interval after an audio call

# Hardware settling cooldown between video sessions (seconds).
# Field-measured 2026-11-20: 1.5 s makes the panel serve a corrupt stream
# after a selector switch; 3 s worked, 5-6 s leaves a safe margin.
# This is the guard for automatic restarts (CALL_END/timeout): waiting keeps
# the panel from cycling and the physical relay from clicking every 2-3 s.
RELAY_SETTLE_COOLDOWN = 5.5

# Intentional selector switches: a call placed 0.02 s or 0.35 s after
# RELEASE keeps the old entrance, so a switch waits for the panel to tear the
# previous call down (RELAY_SETTLE_COOLDOWN). The flip is not fully
# deterministic from the client side (field-measured 2026-11-27: a call from
# idle sometimes advances it and sometimes not), so callers always verify the
# new view instead of trusting the advance.
IMMEDIATE_RESWITCH_SETTLE = RELAY_SETTLE_COOLDOWN

# Entrance route persistence: the relay position is physical state the panel
# does not report, so it survives integration restarts. One fingerprint per
# camera slot is learned from the first frame of each panel; extra references
# cover the same entrance seen under different light (day vs IR/night).
ROUTE_STORE_VERSION = 1
ROUTE_SLOTS = ("cam1", "cam2")
# Manual/idle position of the selector relay (field-stated by the user): in
# manual mode the relay rests on the first camera. The direct (unverified)
# open path uses it to know that a switch is needed for the other entrance.
REST_CAMERA_SLOT = "cam1"
ROUTE_EXTRA_REF_MAX = 3
# A measured frame this far from the slot's existing references is a
# different view of the same entrance (typically day vs night): keep it.
ROUTE_REF_APPEND_MIN = 8
# Do not store a near-duplicate of a reference already known.
ROUTE_REF_DUPLICATE_DISTANCE = 4
# How many decoded frames an unidentified session may consume before the
# route stays "unknown" (a corrupt first frame after a switch is common).
# A switch spends two samples on the relay settling and two more confirming
# the new view, so the budget must cover both phases plus retries.
ROUTE_ID_MAX_ATTEMPTS = 8

# open_entrance choreography: how long to wait for the (new) camera's first
# video SSRC after a start/toggle, and how often to poll the active slot.
# The immediate re-call plus panel re-arm fits comfortably in this window.
CAMERA_SWITCH_TIMEOUT = 20.0
CAMERA_WAIT_POLL = 0.25


def _assign_camera_slot(seen: dict[int, str], active: str | None, ssrc: int) -> str:
    """Map a video SSRC to a camera slot ("cam1"/"cam2").

    Pure function of the learned mapping and the active slot so the policy
    is easy to unit test. Rules:
    - Known SSRC keeps its slot (same camera re-selected).
    - First-ever SSRC takes cam1.
    - Unseen SSRC takes the slot opposite to the currently active one — the
      panel alternates cameras on every new call, and after a power cut both
      SSRCs change, so "the other one than before" is the best available
      guess for which physical camera is now streaming.
    """
    known = seen.get(ssrc)
    if known is not None:
        return known
    if not seen:
        return "cam1"
    if active == "cam1":
        return "cam2"
    if active == "cam2":
        return "cam1"
    used = set(seen.values())
    return "cam2" if "cam1" in used else "cam1"


class ComelitLocalCoordinator(DataUpdateCoordinator[DeviceConfig]):
    """Coordinator that manages the persistent connection and push notifications."""

    # DataUpdateCoordinator types this as ConfigEntry | None; this coordinator
    # is always constructed with one, so narrowing it here removes a dozen
    # union-attr suppressions at the use sites.
    config_entry: ComelitLocalConfigEntry
    _video_reopen_after = 0.0
    shared_panel_mode = False
    ring_video = True
    _shutting_down = False
    last_control_result: ControlResult | None = None

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ComelitLocalConfigEntry,
        host: str,
        port: int,
        token: str,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
            config_entry=entry,
        )
        self.host = host
        self.port = port
        self.token = token
        self.device_name = entry.title
        self.shared_panel_mode = bool(entry.options.get("shared_panel_mode", False))
        self.ring_video = bool(entry.options.get("ring_video", False))
        self._door_lock = asyncio.Lock()
        self._shutting_down = False
        self._client: IconaBridgeClient | None = None
        self._config: DeviceConfig | None = None
        self._video_session: VideoCallSession | None = None
        self._video_stopped_by_user: bool = False
        # Serialize lifecycle changes for HA's identity only. Multiple viewers
        # share its session; this does not exclude other registered device users.
        self._video_start_lock: asyncio.Lock = asyncio.Lock()
        self._video_stop_generation = 0
        # Fires when a video session becomes ready — allows stream_source()
        # to wait briefly instead of returning None while CTPP is in flight.
        self._video_ready_event: asyncio.Event = asyncio.Event()
        self._rtsp_server: LocalRtspServer | None = None
        self._rtsp_url: str | None = None
        self._vip_listener: VipEventListener | None = None
        # LE32 counter sent in the last CTPP init on the shared connection;
        # VIP listener needs it to derive outgoing ACK timestamps
        # (ack_ts = init_ts + 0x01010000, PCAP-verified).
        self._ctpp_init_ts: int = 0
        self.incoming_recovery = IncomingRecovery(self)
        self.clip_recorder = ClipRecorder(self)
        self.visitor_access = VisitorAccess(self)
        self.call_audio = CallAudio(self)
        self.audio_reoffer = bool(self.config_entry.options.get("audio_reoffer", True))
        self.frame_acks = bool(self.config_entry.options.get("frame_acks", False))
        self._last_push_probe_at: float | None = None
        self._media_recovery_attempts: list[float] = []
        self._consumer_failures: list[float] = []
        self._viewer_intents: set[object] = set()
        self._stream_intents: dict[object, float] = {}
        self._keepalive_task: asyncio.Task[None] | None = None
        self._lease_task: asyncio.Task[None] | None = None
        # Serialises answers: a second press while one is in flight waits for it.
        self._answer_lock: asyncio.Lock = asyncio.Lock()
        # Monotonic time the current TCP connection was established (lease recycle).
        self._connected_mono: float = time.monotonic()
        # Tracks whether we were connected on the last health-check so
        # disconnect / reconnect are logged exactly once per transition.
        self._connection_lost: bool = False
        # Last JPEG snapshot captured when passive inbound video started.
        # Set before the ring event fires; never overwritten by outbound video.
        self._last_ring_snapshot: bytes | None = None
        # Ring dedup + missed-call state.  Lives here (not in the VIP
        # listener) because the listener is recreated after every video
        # session — listener-local state would be wiped while the device
        # is still retransmitting the ring.
        self._recent_rings: dict[tuple[str, int], float] = {}
        self._last_ring_mono: float | None = None
        self._inbound_answered: bool = False
        # Caller of the passive inbound session's ring; when the session
        # ends with _inbound_answered still False, missed_call fires
        # (outcome-based — the device-signal path in _on_call_idle can't
        # cover the standard flow because passive video holds the CTPP
        # channel far past the 45s window).
        self._pending_inbound_ring: str | None = None
        self._starting_inbound_session: VideoCallSession | None = None
        # Use an insertion-ordered dict to track callbacks (value is always None).
        # This avoids ValueError on removal and preserves iteration order.
        self._push_callbacks: dict[Callable[[PushEvent], None], None] = {}
        # Async callbacks invoked at the top of async_stop_video, before any
        # RTSP client disconnect.  Lets the camera entity tear down HA's
        # Stream worker gracefully so its container_packets iterator ends
        # cleanly instead of raising "Stream ended; no additional packets"
        # on an EOF from our forced socket close.
        self._on_stop_video: dict[Callable[[], Awaitable[None]], None] = {}
        # Async callbacks invoked after video session becomes ready or is
        # fully torn down.  The camera entity uses this to write a fresh
        # HA state (is_streaming True/False) so the frontend card reacts
        # — without it, picture-entity locks to the transport it picked
        # at first stream_source() call and never upgrades from MJPEG.
        self._on_video_state_change: dict[Callable[[], Awaitable[None]], None] = {}
        # Camera selector tracking. The entrance panel routes two physical
        # cameras (and the door strike) through a selector relay that
        # advances on every new call; each camera encodes RTP with its own
        # SSRC, so the SSRC anchors a session to a slot. Slots are
        # "cam1"/"cam2" and the user-facing labels live in entry options.
        self._camera_slots: dict[int, str] = {}  # video ssrc -> slot
        self._camera_ssrc: int | None = None
        # Panel routing state. cam1 is the panel's natural/default camera:
        # fresh outbound calls always answer on it, and the relay returns
        # there when the panel idles out (field-observed 2026-11-16).
        self._active_camera_slot: str | None = "cam1"
        self._camera_slot_mono: float | None = None  # last slot change (monotonic)
        # Slot the first video SSRC of the session about to start should be
        # assigned ("cam1" for outbound starts, the advance for toggles).
        # Consumed by _on_video_ssrc on the session's first SSRC.
        self._camera_expectation: str | None = None
        # Entrance route identification (2026-11-20). The relay position is
        # physical state the panel never reports, and the RTP SSRC is re-armed
        # on every call, so neither says which entrance is streaming. The view
        # does: one dHash per slot, compared against the session's first
        # decoded frame. References and the last known route are persisted, so
        # the selector survives restarts instead of assuming "cam1".
        self._route_store: Store[dict[str, Any]] = Store(hass, ROUTE_STORE_VERSION, f"{DOMAIN}.route.{entry.entry_id}")
        self._route_refs: dict[str, int] = {}
        self._route_extra_refs: dict[str, list[int]] = {}
        self._route_store_loaded: bool = False
        self._route_id_pending: bool = False
        self._route_id_done: bool = False
        self._route_id_attempts: int = 0
        # First matching slot; a second, agreeing sample is required before
        # accepting a "measured" match (early frames after a switch can still
        # show the previous entrance).
        self._route_id_candidate: str | None = None
        # Frames to discard right after a selector switch (relay settling).
        self._route_id_skip: int = 0
        # How the current slot was decided: "measured" (reference match),
        # "learned" (second entrance seen for the first time), "bootstrap"
        # (first reference, trusting the panel's idle default), "fallback"
        # (armed expectation after an inconclusive frame) or "unknown".
        self._route_confidence: str = "unknown"
        # Set when the panel ends the call and the session is renewed in
        # place. The panel re-arms its encoder then, so the next SSRC change
        # says nothing about the relay: the frames must decide again.
        self._media_reestablished: bool = False
        self._last_video_stop_mono: float = 0.0  # hardware settling timestamp

    @property
    def device_config(self) -> DeviceConfig | None:
        """Return the current device configuration."""
        return self._config

    @property
    def rtsp_url(self) -> str | None:
        """Return the persistent RTSP URL (available after setup)."""
        return self._rtsp_url

    @property
    def rtsp_server(self) -> LocalRtspServer | None:
        """Return the persistent RTSP server instance."""
        return self._rtsp_server

    @property
    def active_camera_slot(self) -> str | None:
        """Return the currently active camera slot ("cam1"/"cam2"), or None."""
        return self._active_camera_slot

    @property
    def camera_ssrc(self) -> int | None:
        """Return the last video RTP SSRC seen, or None when not streaming."""
        return self._camera_ssrc

    @property
    def camera_slot_map(self) -> dict[int, str]:
        """Return the learned video-SSRC -> camera-slot mapping."""
        return dict(self._camera_slots)

    @property
    def route_references(self) -> dict[str, int]:
        """Return the per-slot frame fingerprints used to identify the route."""
        return dict(self._route_refs)

    @property
    def route_extra_references(self) -> dict[str, list[int]]:
        """Return the extra (day/night) fingerprints learned per slot."""
        return {slot: list(refs) for slot, refs in self._route_extra_refs.items()}

    @property
    def route_identification_pending(self) -> bool:
        """True while the session's first frame has not been identified yet."""
        return self._route_id_pending

    @property
    def route_confidence(self) -> str:
        """Return how the last route decision was reached (for diagnostics)."""
        return self._route_confidence

    @property
    def route_verified(self) -> bool:
        """Return True when the displayed slot came from a fingerprinted frame.

        "measured"/"learned"/"bootstrap" are real frame decisions. A failed
        round only keeps the last verified route for reference: the relay may
        have moved since, so the value must not be presented as the truth.
        """
        return self._route_confidence in ("measured", "learned", "bootstrap")

    @property
    def camera_slot_changed_at(self) -> float | None:
        """Return the monotonic time of the last camera-slot change."""
        return self._camera_slot_mono

    def camera_labels(self) -> dict[str, str]:
        """Return the user-facing label for each camera slot (from options)."""
        return {
            "cam1": self.config_entry.options.get(CONF_CAMERA_LABEL_1) or DEFAULT_CAMERA_LABEL_1,
            "cam2": self.config_entry.options.get(CONF_CAMERA_LABEL_2) or DEFAULT_CAMERA_LABEL_2,
        }

    def slot_for_label(self, label: str) -> str | None:
        """Return the camera slot whose user label matches, or None."""
        for slot, slot_label in self.camera_labels().items():
            if slot_label == label:
                return slot
        return None

    def _on_video_ssrc(self, ssrc: int) -> None:
        """Track which camera is streaming from the video RTP SSRC.

        Called by the active session's RtpReceiver whenever the video SSRC
        changes (including the first video packet of a session). The panel
        re-arms its encoder per call, so SSRCs are unique per session and
        cannot identify a physical panel; they only anchor the session to a
        slot. The real entrance comes from the frame fingerprint
        (_identify_route), which runs before this hook: while it is pending
        the slot is left alone rather than guessed.

        After a CALL_END renewal the panel re-arms the encoder too. That new
        SSRC is not a camera change (field-measured 2026-12-12: the selector
        showed "Camera 2" while the frames were still cam1), so the route is
        identified again from the new frames instead.
        """
        if self._route_id_pending:
            # First frame's fingerprint decides — do not overwrite the real
            # route with the SSRC alternation in the meantime.
            self._camera_ssrc = ssrc
            return
        if self._media_reestablished and ssrc != self._camera_ssrc:
            # Same call, new encoder. Trust only the view: skip the settling
            # frames and fingerprint the ones that follow.
            self._media_reestablished = False
            self._camera_ssrc = ssrc
            _LOGGER.debug(
                "Camera selector: new SSRC 0x%08X after a renewal — re-identifying the route",
                ssrc,
            )
            self._begin_route_identification(skip_samples=2)
            return
        known = self._camera_slots.get(ssrc)
        if known is not None:
            new_slot = known
        elif self._camera_expectation is not None:
            new_slot = self._camera_expectation
        else:
            new_slot = _assign_camera_slot(self._camera_slots, self._active_camera_slot, ssrc)
        self._camera_expectation = None
        self._camera_ssrc = ssrc
        if new_slot != self._active_camera_slot:
            self._camera_slots[ssrc] = new_slot
            self._set_active_slot(new_slot, source=f"ssrc 0x{ssrc:08X}")
        elif ssrc not in self._camera_slots:
            self._camera_slots[ssrc] = new_slot

    def _on_media_reestablished(self) -> None:
        """The panel renewed the call in place: the relay may have moved.

        The next new video SSRC belongs to that renewed media, not to a
        camera change; ``_on_video_ssrc`` must fingerprint the frames again
        instead of flipping the slot map.
        """
        self._media_reestablished = True
        _LOGGER.debug("Camera selector: media re-established — the next SSRC waits for a frame check")

    def _set_active_slot(self, slot: str, *, source: str) -> None:
        """Publish a camera slot change to the entities and persist the route."""
        self._active_camera_slot = slot
        self._camera_slot_mono = time.monotonic()
        _LOGGER.info("Camera selector: active camera is now %s (%s)", slot, source)
        self.config_entry.async_create_background_task(
            self.hass,
            self._notify_video_state_change(),
            "comelit-camera-slot-change",
        )

    def _begin_route_identification(self, *, skip_samples: int = 2) -> None:
        """Let the next session's decoded frames decide the active slot.

        ``skip_samples`` discards the first frames of the session. The panel
        moves the selector relay during call setup (field-measured
        2026-11-27: the first decoded frame arrives on the *old* entrance and
        the switch is visible ~1 s later), so fingerprinting the first frames
        would learn/confirm the wrong door. The default discards the first two
        callbacks (~2 s at one sample per second), which lands after the
        switch; the confirmation logic then requires an agreeing second
        sample before accepting a measured match.
        """
        self._route_id_pending = True
        self._route_id_done = False
        self._route_id_attempts = 0
        self._route_id_candidate = None
        self._route_id_skip = skip_samples
        self._route_confidence = "unknown"
        # A renewal flag belongs to the session that armed it; a new
        # identification round supersedes it.
        self._media_reestablished = False
        # A session that is already running may have spent its per-session
        # sample budget on an earlier round; give the new round a full one.
        session = self._video_session
        if session is not None and session.rtp_receiver is not None:
            session.rtp_receiver.reset_frame_callback_budget()

    def _on_video_frame(self, sample: int) -> None:
        """Fingerprint callback: identify the entrance from the next frame."""
        if self._route_id_done:
            return
        if self._route_id_skip > 0:
            self._route_id_skip -= 1
            _LOGGER.debug("Entrance route: discarding a settling frame after the switch")
            return
        self._route_id_done = True
        self.config_entry.async_create_background_task(
            self.hass,
            self._identify_route(sample),
            "comelit-route-identify",
        )

    async def async_wait_for_route(self, timeout: float | None = None) -> str:  # noqa: ASYNC109
        """Wait (bounded) for the active entrance to be identified.

        Returns the decision confidence: "measured", "learned", "bootstrap",
        "fallback", "unknown" or "timeout". Entities use it before acting on
        the slot, so a stale route never drives a switch or a door strike.
        """
        return await self._wait_for_route_identification(timeout)

    async def _wait_for_route_identification(self, timeout: float | None = None) -> str:  # noqa: ASYNC109
        """Wait until the session's first frame has been identified.

        Returns the decision confidence ("measured", "learned", "bootstrap",
        "fallback", "unknown") or "timeout" when no frame was fingerprinted
        within ``timeout`` seconds (module default when omitted).
        """
        if timeout is None:
            timeout = CAMERA_SWITCH_TIMEOUT
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self._route_id_pending:
                return self._route_confidence
            await asyncio.sleep(CAMERA_WAIT_POLL)
        _LOGGER.warning("Entrance route: no identifiable frame within %.0fs", timeout)
        return "timeout"

    async def _identify_route(self, sample: int) -> None:
        """Assign the active slot from a frame fingerprint.

        Order of confidence: a reference match wins ("measured"); with no
        references the current display is learned as the first one
        ("bootstrap"); with exactly one reference a clearly different view is
        the other entrance and is learned ("learned"). An inconclusive frame
        is retried with the next one; when the budget runs out the armed
        expectation is kept ("fallback") or nothing is claimed ("unknown") —
        a wrong slot would strike the wrong door.
        """
        await self._ensure_route_store_loaded()
        self._route_id_attempts += 1
        references: dict[str, int | list[int]] = {
            slot: [reference, *self._route_extra_refs.get(slot, [])] for slot, reference in self._route_refs.items()
        }
        slot, distance = identify(sample, references)
        _LOGGER.debug(
            "Entrance route: frame %d hash=0x%016X best=%s distance=%s",
            self._route_id_attempts,
            sample,
            slot,
            distance,
        )
        confidence = "measured"
        if slot is None and not self._route_refs:
            bootstrap = self._active_camera_slot or "cam1"
            self._route_refs[bootstrap] = sample
            slot = bootstrap
            distance = 0
            confidence = "bootstrap"
            _LOGGER.info(
                "Entrance route: learned the first reference for %s — "
                "use comelit_intercom.calibrate_camera if the label is wrong",
                bootstrap,
            )
        elif slot is None and len(self._route_refs) == 1:
            known_slot, known_ref = next(iter(self._route_refs.items()))
            known_refs = [known_ref, *self._route_extra_refs.get(known_slot, [])]
            known_distance = min(hamming(sample, reference) for reference in known_refs)
            if known_distance >= LEARN_DISTANCE:
                missing = "cam2" if known_slot == "cam1" else "cam1"
                self._route_refs[missing] = sample
                slot = missing
                distance = known_distance
                confidence = "learned"
                _LOGGER.info(
                    "Entrance route: learned the second reference for %s (distance %d from %s)",
                    missing,
                    distance,
                    known_slot,
                )
        if slot is None:
            if self._route_id_attempts < ROUTE_ID_MAX_ATTEMPTS:
                # Usually a corrupt frame right after the relay settled —
                # let the next decoded frame try again.
                self._route_id_done = False
                _LOGGER.debug(
                    "Entrance route: frame %d inconclusive (best distance %s)",
                    self._route_id_attempts,
                    distance,
                )
                return
            fallback = self._camera_expectation
            self._camera_expectation = None
            confidence = "fallback" if fallback is not None else "unknown"
            # Never publish an unverified slot: the panel's relay cannot be
            # read back, and a wrong label both misleads the user and makes
            # the matching selection a no-op (field-measured 2026-12-12:
            # three toggles showed the same view while the label alternated).
            # The last verified route stays on display; callers that act on
            # the route refuse "fallback"/"unknown" anyway.
            _LOGGER.warning(
                "Entrance route: could not identify the streaming panel "
                "after %d frames (best distance %s) — keeping the last "
                "verified route (%s)",
                self._route_id_attempts,
                distance,
                self._active_camera_slot,
            )
        else:
            if confidence == "measured" and self._route_id_candidate != slot:
                # First sighting of this slot. A single frame is not enough:
                # right after a switch the panel can still deliver frames from
                # the previous entrance, which would confirm the wrong door.
                self._route_id_candidate = slot
                if self._route_id_attempts < ROUTE_ID_MAX_ATTEMPTS:
                    self._route_id_done = False
                    _LOGGER.debug(
                        "Entrance route: frame %d tentative %s (distance %s), waiting for an agreeing sample",
                        self._route_id_attempts,
                        slot,
                        distance,
                    )
                    return
            self._route_id_candidate = None
            self._camera_expectation = None
            if confidence == "measured":
                # Same entrance under different light (day vs IR/night) is a
                # new reference, not a new slot: keep it so the next session
                # at this time of day identifies instead of failing.
                self._remember_view(slot, sample, distance)
            if slot != self._active_camera_slot:
                self._set_active_slot(slot, source=f"identified ({confidence}, distance {distance})")
            else:
                _LOGGER.debug(
                    "Entrance route: confirmed %s (%s, distance %s)",
                    slot,
                    confidence,
                    distance,
                )
            if self._camera_ssrc is not None:
                self._camera_slots[self._camera_ssrc] = slot
        self._route_confidence = confidence
        self._media_reestablished = False
        self._route_id_pending = False
        await self._save_route_state()

    def _remember_view(self, slot: str, sample: int, distance: int | None) -> None:
        """Keep a distinct view (day vs IR/night) of an identified slot."""
        if distance is None or distance < ROUTE_REF_APPEND_MIN:
            return
        existing = [self._route_refs.get(slot), *self._route_extra_refs.get(slot, [])]
        if any(
            reference is not None and hamming(sample, reference) <= ROUTE_REF_DUPLICATE_DISTANCE
            for reference in existing
        ):
            return
        extras = self._route_extra_refs.setdefault(slot, [])
        extras.append(sample)
        del extras[:-ROUTE_EXTRA_REF_MAX]
        _LOGGER.debug(
            "Entrance route: stored an extra %s reference (distance %s)",
            slot,
            distance,
        )

    async def async_calibrate_camera(self, label: str) -> None:
        """Store the live view as the reference for a camera slot.

        Use it after relabeling the entrances, after a panel power cut, or
        when the automatic first-sight learning picked the wrong slot.
        """
        slot = self.slot_for_label(label)
        if slot is None:
            raise RuntimeError(f"Unknown entrance label: {label!r}")
        session = self._video_session
        if session is None or not session.active or session.rtp_receiver is None:
            raise RuntimeError("No active video session — start the camera first")
        jpeg = session.rtp_receiver.latest_frame
        if not jpeg:
            raise RuntimeError("No decoded frame yet — try again in a second")
        sample = await self.hass.async_add_executor_job(fingerprint, jpeg)
        if sample is None:
            raise RuntimeError("Could not read the current frame")
        await self._ensure_route_store_loaded()
        if slot not in self._route_refs:
            self._route_refs[slot] = sample
        else:
            extras = self._route_extra_refs.setdefault(slot, [])
            if sample != self._route_refs[slot] and sample not in extras:
                # Keep the existing reference: an explicit calibration adds
                # the view being shown (typically the night one) instead of
                # discarding the previous one.
                extras.append(sample)
                del extras[:-ROUTE_EXTRA_REF_MAX]
        self._route_id_pending = False
        self._route_id_done = True
        self._route_confidence = "measured"
        self._set_active_slot(slot, source="calibrated from the live frame")
        await self._save_route_state()
        _LOGGER.info("Entrance route: calibrated %s (%s)", slot, label)

    async def _ensure_route_store_loaded(self) -> None:
        """Restore the last known route and the reference fingerprints."""
        if self._route_store_loaded:
            return
        self._route_store_loaded = True
        try:
            data = await self._route_store.async_load()
        except Exception:
            _LOGGER.debug("Could not load the entrance route state", exc_info=True)
            return
        if not data:
            return
        slot = data.get("slot")
        if slot in ROUTE_SLOTS:
            self._active_camera_slot = slot
        refs = data.get("refs") or {}
        # Filter out degenerate hashes (all-zero, uniform frames) that would
        # incorrectly identify a dark camera as a specific entrance.
        self._route_refs = {
            key: int(value)
            for key, value in refs.items()
            if key in ROUTE_SLOTS and isinstance(value, int | float) and is_usable_hash(int(value))
        }
        extra = data.get("extra_refs") or {}
        self._route_extra_refs = {
            key: [int(item) for item in value if is_usable_hash(int(item))]
            for key, value in extra.items()
            if key in ROUTE_SLOTS and isinstance(value, list)
        }
        _LOGGER.debug(
            "Entrance route restored: slot=%s, references=%s, extra=%s",
            self._active_camera_slot,
            sorted(self._route_refs),
            {slot: len(items) for slot, items in self._route_extra_refs.items()},
        )

    async def _save_route_state(self) -> None:
        """Persist the route and references so a restart does not guess."""
        try:
            await self._route_store.async_save(
                {
                    "slot": self._active_camera_slot,
                    "refs": dict(self._route_refs),
                    "extra_refs": {slot: list(items) for slot, items in self._route_extra_refs.items()},
                }
            )
        except Exception:
            _LOGGER.debug("Could not persist the entrance route state", exc_info=True)

    def _arm_outbound_camera_expectation(self) -> None:
        """Prepare route identification for an outbound (non-toggle) start.

        The relay position is not deterministic from the client side: a plain
        call from idle sometimes advances it and sometimes does not
        (field-measured 2026-11-27), independent of how long the panel was
        idle. The first usable decoded frames therefore decide the slot; the
        armed expectation (last known route) is only the fallback when
        identification fails, and callers that must strike a door refuse on
        that fallback.
        """
        if self._camera_expectation is None:
            self._camera_expectation = self._active_camera_slot
        self._begin_route_identification()

    async def async_toggle_camera_selection(self) -> str | None:
        """Advance the entrance panel's camera/door routing by one step.

        Panel model (field-measured 2026-11-26/27): a call placed on a panel
        that has fully torn down (media stopped) usually advances the relay,
        while re-calling 0.02 s or 0.35 s after RELEASE keeps the old entrance.
        The panel is not fully deterministic — a call from idle can advance it
        too, and a switch can land on a dead/noisy camera input — so the relay
        position is never assumed: the new session's frames are fingerprinted
        and callers must verify before striking a door.

        Returns the active slot after the toggle ("cam1"/"cam2"), or None
        if the new camera's SSRC hasn't been seen yet.
        """
        if not self._config:
            raise RuntimeError("Not configured")
        pre = self._active_camera_slot
        had_session = self._video_session is not None and self._video_session.active
        if self._video_session is not None:
            await self.async_stop_video()
        if had_session:
            # A call placed on the settled panel flips the relay to the other
            # entrance; this is only the fallback if identification fails.
            self._camera_expectation = {"cam1": "cam2", "cam2": "cam1"}.get(pre) if pre is not None else None
        else:
            # From idle, keep the last known route and let the first frame
            # decide; "cam1" is only the bootstrap when nothing is known yet.
            self._camera_expectation = pre if pre in ("cam1", "cam2") else "cam1"
        # The first frames after the call can still belong to the old
        # entrance (the panel switches during call setup): skip them instead
        # of learning the wrong door.
        self._begin_route_identification(skip_samples=2)
        # A camera switch must re-call as soon as the relay has settled, as
        # 1.6.0 did (5.5 s). The 20 s audio-reopen delay added by the new
        # base pushes the call_out past the window in which the panel treats
        # it as a fresh call, and the relay never advances (field-measured
        # 2026-12-12: three toggles, identical frame). The delay still
        # applies to a plain manual-view restart.
        self._video_reopen_after = 0.0
        await self.async_start_video(
            auto_timeout=True,
            by_user=True,
            force_restart=True,
            relay_settle=IMMEDIATE_RESWITCH_SETTLE,
        )
        return self._active_camera_slot

    async def async_probe_selector(self, cycles: int = 3) -> list[dict[str, Any]]:
        """Measure whether one call from rest advances the selector relay.

        Safe by design: it only starts/stops sessions and fingerprints the
        first frames, exactly like a plain view, and never strikes a door.
        After recording the current route it repeats stop + hardware settle +
        one call + identification. Strict alternation (cam1 → cam2 → cam1 …)
        proves a single call from rest is enough; a repeated slot means the
        panel did not advance and the direct path needs its priming call.
        """
        if not self._config or not self._client:
            raise RuntimeError("Not connected")

        if getattr(self, "_selector_phase", "idle") in ("baseline", "settling", "sampling"):
            raise RuntimeError("A selector probe is already in progress")
        generation = getattr(self, "_video_stop_generation", 0)

        def check_cancelled() -> None:
            if generation != getattr(self, "_video_stop_generation", 0) or self.inbound_ring_pending:
                raise RuntimeError("Selector probe cancelled by Stop or an incoming call")

        check_cancelled()
        try:
            results: list[dict[str, Any]] = []

            self._selector_phase = "baseline"
            # Baseline: identify where the relay is now (start a view if idle).
            if self._video_session is None or not self._video_session.active:
                await self.async_start_video(auto_timeout=True, by_user=True)
            confidence = await self._wait_for_route_identification()
            results.append({"step": 0, "slot": self._active_camera_slot, "confidence": confidence})
            _LOGGER.info(
                "Selector probe baseline: slot=%s (%s)",
                self._active_camera_slot,
                confidence,
            )

            for step in range(1, cycles + 1):
                self._selector_phase = "settling"
                check_cancelled()
                await self.async_stop_video()
                self._video_reopen_after = 0.0
                # async_stop_video already stamped the cooldown clock; wait the
                # proven settle explicitly so the next call sees a released panel.
                await asyncio.sleep(RELAY_SETTLE_COOLDOWN)
                check_cancelled()
                self._selector_phase = "sampling"
                await self.async_start_video(
                    auto_timeout=True,
                    by_user=True,
                    force_restart=True,
                    relay_settle=0.0,
                )
                confidence = await self._wait_for_route_identification()
                results.append({"step": step, "slot": self._active_camera_slot, "confidence": confidence})
                _LOGGER.info(
                    "Selector probe call %d: one call from rest landed on %s (%s)",
                    step,
                    self._active_camera_slot,
                    confidence,
                )

            self._selector_phase = "complete"
            self._selector_probe_results = results
            _LOGGER.info("Selector probe results: %s", results)
            return results
        except BaseException:
            self._selector_phase = "cancelled_or_failed"
            raise

    async def _open_ctpp_channels(self, client: IconaBridgeClient, config: DeviceConfig) -> int:
        """Open CTPP + CSPB channels and run the full init handshake.

        Called at setup and reconnect when notifications are enabled. When
        notifications are disabled, CTPP is opened lazily by door/video.

        Returns the init_ts used in the handshake so the VIP listener can
        derive its outgoing ACK timestamps from the same value.
        """
        our_addr = f"{config.apt_address}{config.apt_subaddress}"
        ctpp = await client.open_channel("CTPP", ChannelType.UAUT, extra_data=our_addr)
        cspb = client.get_channel("CSPB")
        if cspb is None or not cspb.is_open:
            await client.open_channel("CSPB", ChannelType.UAUT)
        ts = int(time.time()) & 0xFFFFFFFF
        answers = await ctpp_register(
            client,
            ctpp,
            config.apt_address,
            config.apt_subaddress,
            our_addr,
            ts,
        )
        self._ctpp_init_ts = ts
        _LOGGER.info(
            "CTPP channels opened for VIP events (address=%s, ts=0x%08X, answers=%d)",
            our_addr,
            ts,
            answers,
        )
        return ts

    def _apply_config_overrides(self, config: DeviceConfig) -> None:
        """Apply the options that override values reported by the panel.

        ``apt_subaddress`` is the only one: the panel reports the indoor
        unit's subaddress (4 on the field install), which never advances the
        entrance selector. The mobile-app identity (1) does, so the user can
        switch without patching the integration.
        """
        raw = self.config_entry.options.get(CONF_APT_SUBADDRESS)
        if raw in (None, ""):
            return
        try:
            sub = int(raw)
        except TypeError, ValueError:
            _LOGGER.warning("Ignoring invalid subaddress option: %r", raw)
            return
        if sub != config.apt_subaddress:
            _LOGGER.info(
                "Subaddress override: %d (panel reports %d)",
                sub,
                config.apt_subaddress,
            )
        config.apt_subaddress = sub

    async def async_setup(self) -> None:
        """Connect, authenticate, fetch config, and register for push."""
        client = IconaBridgeClient(self.host, self.port)
        await client.connect()
        try:
            await authenticate(client, self.token)
            self._config = await get_device_config(client)
            self._apply_config_overrides(self._config)
            await register_push(client, self._config, self._on_push_event)
        except Exception:
            await client.disconnect()
            raise

        self._client = client
        self._connected_mono = time.monotonic()
        client.set_disconnect_callback(self._on_client_disconnect)

        # Restore the last known relay position and frame references before
        # any session arms its expectation, so a plain start does not assume
        # cam1 and mislabel the display after a restart.
        await self._ensure_route_store_loaded()

        # Start VIP event listener for doorbell ring detection, unless disabled.
        # The PUSH channel is one-shot FCM registration; actual call events
        # arrive as binary VIP messages on the CTPP channel.
        if self.config_entry.options.get(CONF_ENABLE_NOTIFICATIONS, True):
            try:
                init_ts = await self._open_ctpp_channels(client, self._config)
                vip = VipEventListener(
                    client,
                    self._config,
                    self._on_push_event,
                    init_ts=init_ts,
                    on_inbound_ring=self._on_inbound_ring,
                    on_call_idle=self._on_call_idle,
                )
                await vip.start()
                self._vip_listener = vip
            except Exception:
                _LOGGER.warning("Failed to start VIP event listener", exc_info=True)
        else:
            _LOGGER.info("VIP event listener disabled via options")

        self._start_keepalive()

        # Start persistent RTSP server so go2rtc can connect immediately
        if not self._rtsp_server:
            rtsp = LocalRtspServer(
                microphone_gain=float(self.config_entry.options.get(CONF_MICROPHONE_GAIN, DEFAULT_MICROPHONE_GAIN))
            )
            self._rtsp_url = await rtsp.start()
            self._rtsp_server = rtsp
            _LOGGER.info("Persistent RTSP server started: %s", self._rtsp_url)
            await self._register_go2rtc_stream()

        self.async_set_updated_data(self._config)
        _LOGGER.info(
            "Comelit setup complete: %d doors, %d cameras",
            len(self._config.doors),
            len(self._config.cameras),
        )

    async def _reconnect(self) -> None:
        """Tear down old connection and re-establish everything."""
        if self._shutting_down:
            raise RuntimeError("Comelit is shutting down")
        self._cancel_keepalive()
        # Stop any active video session before disconnecting — a concurrent
        # session.start() holds a reference to the old client and will hang
        # for READ_TIMEOUT (30s) waiting for channel opens that will never
        # arrive once the TCP socket is closed.
        if self._video_session:
            with contextlib.suppress(Exception):
                await self._video_session.stop(reason="reconnect")
            self._video_session = None
            self._video_ready_event.clear()
            if self._rtsp_server:
                self._rtsp_server.mark_not_ready()
                self._rtsp_server.disconnect_clients()

        if self._vip_listener:
            with contextlib.suppress(Exception):
                await self._vip_listener.stop()
            self._vip_listener = None

        old_client = self._client
        self._client = None
        if old_client:
            try:
                await old_client.disconnect()
            except Exception:
                _LOGGER.debug("Error disconnecting old client", exc_info=True)

        client = IconaBridgeClient(self.host, self.port)
        try:
            await client.connect()
            await authenticate(client, self.token)
            self._config = await get_device_config(client)
            self._apply_config_overrides(self._config)
            await register_push(client, self._config, self._on_push_event)
        except Exception:
            # Clean up the new client if setup fails partway through
            with contextlib.suppress(Exception):
                await client.disconnect()
            raise

        self._client = client
        self._connected_mono = time.monotonic()
        client.set_disconnect_callback(self._on_client_disconnect)

        if self.config_entry.options.get(CONF_ENABLE_NOTIFICATIONS, True):
            try:
                init_ts = await self._open_ctpp_channels(client, self._config)
                vip = VipEventListener(
                    client,
                    self._config,
                    self._on_push_event,
                    init_ts=init_ts,
                    on_inbound_ring=self._on_inbound_ring,
                    on_call_idle=self._on_call_idle,
                )
                await vip.start()
                self._vip_listener = vip
            except Exception:
                _LOGGER.warning("Failed to start VIP listener on reconnect", exc_info=True)

        self._start_keepalive()
        self._connection_lost = False
        ir.async_delete_issue(self.hass, DOMAIN, "auth_failed")
        _LOGGER.info("Comelit reconnected successfully")

    async def async_shutdown(self) -> None:
        """Disconnect from the device."""
        self._shutting_down = True
        if access := getattr(self, "visitor_access", None):
            access.cancel()
        if recorder := getattr(self, "clip_recorder", None):
            await recorder.stop()
        self.request_video_stop()
        self._cancel_keepalive()
        await self.async_stop_video()
        if self._vip_listener:
            with contextlib.suppress(Exception):
                await self._vip_listener.stop()
            self._vip_listener = None
        if self._rtsp_server:
            await self._deregister_go2rtc_stream()
            with contextlib.suppress(Exception):
                await self._rtsp_server.stop()
            self._rtsp_server = None
            self._rtsp_url = None
        if self._client:
            await self._client.disconnect()
            self._client = None

    def add_push_callback(self, callback: Callable[[PushEvent], None]) -> Callable[[], None]:
        """Register a push event callback. Returns a callable that removes it."""
        self._push_callbacks[callback] = None

        def _remove() -> None:
            self._push_callbacks.pop(callback, None)

        return _remove

    def add_stop_video_callback(self, callback: Callable[[], Awaitable[None]]) -> Callable[[], None]:
        """Register an async callback invoked when video is stopped."""
        self._on_stop_video[callback] = None

        def _remove() -> None:
            self._on_stop_video.pop(callback, None)

        return _remove

    def add_video_state_change_callback(self, callback: Callable[[], Awaitable[None]]) -> Callable[[], None]:
        """Register an async callback invoked after video becomes ready or stops."""
        self._on_video_state_change[callback] = None

        def _remove() -> None:
            self._on_video_state_change.pop(callback, None)

        return _remove

    async def _notify_video_state_change(self) -> None:
        """Fire all registered video state-change callbacks."""
        for cb in list(self._on_video_state_change):
            try:
                await cb()
            except Exception:
                _LOGGER.exception("Error in video state change callback")

    def _on_push_event(self, event: PushEvent) -> None:
        """Dispatch a push event to all registered callbacks."""
        for cb in list(self._push_callbacks):
            try:
                cb(event)
            except Exception:
                _LOGGER.exception("Error in push callback")

    async def async_set_microphone_gain(self, gain: str) -> None:
        """Apply and persist microphone gain without reloading the integration."""
        if gain not in MICROPHONE_GAIN_PROFILES:
            raise ValueError("Unsupported microphone gain")
        if self._rtsp_server:
            self._rtsp_server.set_microphone_gain(float(gain))
        self.hass.config_entries.async_update_entry(
            self.config_entry, options={**self.config_entry.options, CONF_MICROPHONE_GAIN: gain}
        )
        await self._notify_video_state_change()

    async def async_open_entrance(
        self,
        label: str,
        *,
        stop_after: bool = False,
        relay: int | None = None,
        verify: bool = True,
    ) -> None:
        """Open the door routed to the entrance identified by a camera label.

        v2 choreography — make sure the panel's physical selector relay routes
        the requested camera/door pair before firing the door relay, so "abrir
        urbanización" can never strike the wrong door:

        1. Resolve ``label`` to a camera slot via the configured labels.
        2. Ensure a video session is running and its first frame has been
           fingerprinted; refuse to open when the view is inconclusive.
        3. While the active slot differs from the target: advance the selector
           (one stop + force-restart call = one relay click) and wait for the
           new view to be identified. Bounded to 3 advances (two slots plus
           margin) so a misbehaving panel cannot hammer the relay.
        4. Fire the door relay: `async_open_door` ends the session first and
           uses the OPEN + CONFIRM sequence (the in-call frames did not
           actuate the relay in field tests; the physical relay keeps the
           route when the call ends).
        5. ``stop_after`` ends the session; by default it stays on while watched,
           with the unattended-call timeout applying after viewers leave.

        ``verify=False`` selects the direct path: no fingerprint, just advance
        the relay one step from the manual rest position and strike. It is the
        short sequence the user asked for when they are physically at the
        intercom; the view is not proof, so the select entity is left
        unverified ("assumed") instead of claiming a camera.
        """
        if not self._config or not self._client:
            raise RuntimeError("Not connected")
        target = self.slot_for_label(label)
        if target is None:
            raise RuntimeError(f"Unknown entrance label: {label!r}")

        if not verify:
            await self._async_open_entrance_direct(target, label, relay=relay)
            if stop_after:
                await self.async_stop_video()
            return

        session = self._video_session
        if session is None or not session.active:
            await self.async_start_video(auto_timeout=True, by_user=True)
        confidence = await self._wait_for_route_identification()
        if self._active_camera_slot is None:
            raise RuntimeError("Camera did not start streaming — cannot determine the active entrance")
        if confidence in ("unknown", "fallback", "timeout"):
            raise RuntimeError(
                "Could not verify which entrance is routed "
                f"({confidence}) — not opening. Calibrate with "
                "comelit_intercom.calibrate_camera or check the camera view."
            )

        for attempt in range(3):
            if self._active_camera_slot == target:
                break
            _LOGGER.info(
                "open_entrance: advancing selector towards %s (attempt %d, active=%s)",
                label,
                attempt + 1,
                self._active_camera_slot,
            )
            await self.async_toggle_camera_selection()
            confidence = await self._wait_for_route_identification()
            if confidence in ("unknown", "fallback", "timeout"):
                # The relay moved but the encoder came up on a dead/noisy
                # input (field-seen 2026-11-27: the urbanización camera can
                # take a while to warm up). Retry the advance instead of
                # giving up: the loop bound is what keeps the relay from
                # being hammered, and a strike still requires a verified view.
                _LOGGER.warning(
                    "open_entrance: switch %d produced no verifiable view (%s) — retrying",
                    attempt + 1,
                    confidence,
                )
                continue
            if self._active_camera_slot == target:
                break
        else:
            raise RuntimeError(
                f"Selector did not reach {label!r} — active camera is "
                f"{self._active_camera_slot} (last check: {confidence})"
            )

        door = self._door_for_entrance(label)
        if relay is None:
            await self.async_open_door(door)
        else:
            await self.async_open_door(door, relay=relay)
        _LOGGER.info(
            "open_entrance: door relay fired for %r (camera %s, relay=%s)",
            label,
            target,
            relay if relay is not None else door.output_index,
        )

        if stop_after:
            await self.async_stop_video()

    def _door_for_entrance(self, label: str) -> Door:
        """Return the configured door that belongs to an entrance label."""
        doors = self._config.doors if self._config else []
        if not doors:
            raise RuntimeError("No doors configured on the panel")
        door = doors[0]
        if len(doors) > 1:
            matches = [d for d in doors if label.lower() in (d.name or "").lower()]
            if matches:
                door = matches[0]
            else:
                _LOGGER.warning(
                    "open_entrance: %d doors and none named %r — opening the first",
                    len(doors),
                    label,
                )
        return door

    async def _async_open_entrance_direct(self, target: str, label: str, *, relay: int | None = None) -> None:
        """Advance the relay one step and open, without image verification.

        Intended for the manual use case: the selector rests on
        ``REST_CAMERA_SLOT``, the user asks for the other entrance and accepts
        that the relay move is not confirmed from the camera image. With a
        session already running on the target the extra click is skipped.

        An idle ``assumed`` route is deliberately NOT trusted: the relay
        returns to its rest position on its own after a while (field-confirmed
        2026-12-13), so skipping the switch based on the last direct open
        struck the previous entrance on a later press. From idle the full
        priming + settle + switching sequence always runs.
        """
        door = self._door_for_entrance(label)
        session_active = self._video_session is not None and self._video_session.active
        same_route = (
            session_active
            and self._active_camera_slot == target
            and self._route_confidence
            in (
                "measured",
                "learned",
                "bootstrap",
                "assumed",
            )
        )
        rest_at_target = not session_active and target == REST_CAMERA_SLOT
        if same_route or rest_at_target:
            _LOGGER.info(
                "open_entrance (direct): relay already routed to %s — opening",
                target,
            )
        else:
            await self._async_switch_relay_direct(target)

        await self.async_open_door(door, relay=relay)
        # No fingerprint was taken: remember the position as assumed, not
        # verified. The select entity reports it as unknown (route_verified
        # only accepts measured/learned/bootstrap); it is not used to skip a
        # later switch because the relay goes back to rest on its own.
        self._active_camera_slot = target
        self._route_confidence = "assumed"
        self._route_id_pending = False
        self._route_id_done = True
        await self._notify_video_state_change()
        _LOGGER.info(
            "open_entrance (direct): door relay fired for %r (camera %s, relay=%s)",
            label,
            target,
            relay if relay is not None else door.output_index,
        )

    async def _async_switch_relay_direct(self, target: str) -> None:
        """Advance the selector one step with the shortest proven sequence.

        The relay advances when a new call_init follows a fully released,
        previously accepted call (see the HANGUP/ZERO fix). From idle that
        needs a priming call first, because a call from rest alone does not
        move the selector; with a session already running the priming call is
        skipped and the switch is a single stop + start. The 5.5 s hardware
        settle is kept: a too-short release lands on the old entrance and
        would strike the wrong door.
        """
        self._video_stopped_by_user = False
        if not (self._video_session and self._video_session.active):
            _LOGGER.info("open_entrance (direct): priming call from the rest position")
            # The priming call lands on the manual rest camera; label it as
            # such while it lasts (it is released a moment later).
            self._camera_expectation = REST_CAMERA_SLOT
            await self.async_start_video(auto_timeout=True, by_user=True, identify_route=False)
        await self.async_stop_video()
        self._video_reopen_after = 0.0
        self._camera_expectation = target
        self._route_id_pending = False
        self._route_id_done = True
        self._route_confidence = "unknown"
        await self.async_start_video(
            auto_timeout=True,
            by_user=True,
            force_restart=True,
            relay_settle=IMMEDIATE_RESWITCH_SETTLE,
            identify_route=False,
        )

    async def async_open_door(self, door: Door, *, relay: int | None = None) -> None:
        """Open a door.

        Three paths depending on what CTPP channel is currently open:

        1. Video active — send a single 0x1840/0x000D on the video CTPP channel
           (PCAP-verified Android app behaviour; no new channel or 6-step sequence).
        2. VIP listener has CTPP open (notifications ON, no video) — reuse it,
           fire OPEN_DOOR + CONFIRM directly (~30ms, no init overhead).
        3. No CTPP open (notifications OFF) — open a transient CTPP channel,
           run full init, send commands, close channel.
        """
        if not self._config or not self._client:
            raise RuntimeError("Not connected")
        if relay is not None:
            door = dataclasses.replace(door, output_index=relay)
        strategy = self.config_entry.options.get("door_strategy", "auto")
        if strategy == "transaction" or self._uses_peer_tap(door):
            await self._async_shared_control(door)
            return
        if strategy == "legacy":
            await self._async_legacy_door(door)
            return
        if strategy == "standalone" and self._video_session is not None:
            await self.async_stop_video()
        # A ring's passive video may still be starting: wait for it, since the
        # panel ignores a plain open while it rings.
        if self._video_session is None and self._ring_recent() and self._video_start_lock.locked():
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(DOOR_RING_VIDEO_WAIT):
                    await self._video_ready_event.wait()
        if self._video_session and self._video_session.active:
            answered_for_door = False
            if self._pending_inbound_ring is not None and not self._inbound_answered:
                _LOGGER.info("Door open during an unanswered ring — answering first")
                answered_for_door = await self.async_answer_inbound(wait_audio=False)
            our_addr = f"{self._config.apt_address}{self._config.apt_subaddress}"
            entrance_addr = self._config.caller_address or our_addr
            await self._video_session.async_open_door_on_ctpp(our_addr, entrance_addr, door.output_index)
            if answered_for_door:
                self.config_entry.async_create_background_task(
                    self.hass, self._hangup_after_door_open(), "comelit-door-hangup"
                )
        else:
            try:
                await open_door(self.host, self.port, self.token, self._client, self._config, door)
            except DoorOpenError as err:
                if isinstance(err.__cause__, AuthenticationError):
                    self.config_entry.async_start_reauth(self.hass)
                raise

        self._report_control(
            ControlResult(
                ControlStatus.UNCERTAIN,
                door.apt_address,
                door.output_index,
                door.module_index,
                True,
                detail="Compatibility command dispatched without matched panel completion",
            )
        )

    def _report_control(self, result: ControlResult) -> None:
        self.last_control_result = result
        self._on_push_event(
            PushEvent(
                event_type="control_result", apt_address=result.target, timestamp=time.time(), raw=result.as_dict()
            )
        )

    async def _async_shared_control(self, door: Door) -> None:
        """Use a separate CTP transaction on the shared, registered channel."""
        if self._shutting_down:
            raise RuntimeError("Comelit is shutting down")
        if not hasattr(self, "_door_lock"):
            self._door_lock = asyncio.Lock()
        async with asyncio.timeout(60), self._door_lock, self._video_start_lock:
            if self._client is None or not self._client.connected:
                await self._reconnect()
            if self._client is None or self._config is None:
                raise RuntimeError("Comelit is not connected")
            channel = self._client.get_channel("CTPP")
            if channel is None or not channel.is_open:
                await self._open_ctpp_channels(self._client, self._config)
                channel = self._client.get_channel("CTPP")
            if channel is None:
                raise RuntimeError("No CTPP registration available")
            source = f"{self._config.apt_address}{self._config.apt_subaddress}"
            result = await execute_control(self._client, channel, source, door)
            self._report_control(result)
            if result.status == ControlStatus.REFUSED:
                raise DoorOpenError(f"Panel refused the control (cause {result.cause})")

    def _uses_peer_tap(self, door: Door) -> bool:
        if not self._config or not self._config.raw:
            return False
        actions = self._config.raw.get("vip", {}).get("user-parameters", {}).get("opendoor-actions", [])
        if isinstance(actions, dict):
            actions = [actions]
        return any(
            isinstance(item, dict)
            and item.get("action") == "peer"
            and item.get("apt-address") in (None, "", door.apt_address)
            and str(item.get("output-index", door.output_index)) == str(door.output_index)
            for item in actions
        )

    async def _async_legacy_door(self, door: Door) -> None:
        """Give single-client panels an exclusive bounded door connection."""
        from .comelit_client import IconaBridgeClient as LegacyClient
        from .entity_migration import door_control

        if not hasattr(self, "_door_lock"):
            self._door_lock = asyncio.Lock()
        async with asyncio.timeout(90), self._door_lock:
            watched = bool(self._rtsp_server and self._rtsp_server.client_count)
            async with self._video_start_lock:
                await self._async_stop_video_locked()
                self._cancel_keepalive()
                if self._vip_listener:
                    await self._vip_listener.stop()
                    self._vip_listener = None
                if self._client:
                    self._client.set_disconnect_callback(None)
                    await self._client.disconnect()
                    self._client = None
                client = LegacyClient(self.host, self.port)
                succeeded = False
                restore_error: Exception | None = None
                try:
                    async with asyncio.timeout(60):
                        await client.connect()
                        if await client.authenticate(self.token) != 200:
                            raise AuthenticationError("Door authentication failed")
                        assert self._config is not None and self._config.raw is not None
                        vip = self._config.raw["vip"]
                        if door.is_actuator:
                            await client.open_actuator(vip, door_control(door))
                        else:
                            await client.open_door(vip, door_control(door))
                        succeeded = True
                finally:
                    await client.shutdown()
                    if not self._shutting_down:
                        try:
                            await self._reconnect()
                        except Exception as err:
                            restore_error = err
            if succeeded:
                self._report_control(
                    ControlResult(
                        ControlStatus.UNCERTAIN,
                        door.apt_address,
                        door.output_index,
                        door.module_index,
                        True,
                        detail="Legacy command sent; no matched completion",
                    )
                )
            if restore_error is not None:
                raise DoorOpenError(
                    "Door command sent, but the Comelit connection could not be restored"
                ) from restore_error
            if watched and not self._shutting_down and not self._video_stopped_by_user:
                await self.async_start_video(by_user=True)

    async def async_start_video(  # noqa: C901
        self,
        auto_timeout: bool = True,
        by_user: bool = False,
        force_restart: bool = False,
        relay_settle: float | None = None,
        identify_route: bool = True,
        entrance_address: str | None = None,
        enable_audio: bool = True,
        reset_recovery_budget: bool = True,
    ) -> VideoCallSession:
        """Start a video call session.

        Wait for HA's current negotiation and reuse its active session. A
        second HA viewer must not hang up the existing call. Other registered
        users have their own identities and are not managed by this lock.

        Args:
            auto_timeout: stop the session after VIDEO_SESSION_TIMEOUT seconds.
            by_user: True when called from an explicit user action (button press).
                     False for auto-restarts from CALL_END / timeout callbacks.
                     Auto-restarts are silently dropped if the user has
                     since stopped video (prevents a stale async_create_task
                     from overriding a user stop and causing an infinite
                     go2rtc reconnect loop).
            force_restart: tear down an active session and start a new call
                           (used by the camera selector toggle).
            relay_settle: override the hardware settling cooldown before the
                          new call (defaults to RELAY_SETTLE_COOLDOWN).
            identify_route: fingerprint the new frames (default). Set False
                          for the direct switch-and-open path, which trusts
                          the route the panel was told to move to.
        """
        recovery = getattr(self, "incoming_recovery", None)
        if recovery is not None and recovery.pending and not self.inbound_ring_pending:
            raise VideoCallError(translation_domain=DOMAIN, translation_key="incoming_session_unavailable")
        if self._shutting_down:
            raise RuntimeError("Comelit is shutting down")
        if not self._config:
            raise RuntimeError("Not configured")

        stop_generation = getattr(self, "_video_stop_generation", 0)
        async with self._video_start_lock:
            if stop_generation != getattr(self, "_video_stop_generation", 0):
                raise RuntimeError("Video start cancelled by a newer stop request")
            if not self._client:
                raise RuntimeError("Not connected")

            # Drop auto-restarts that arrive after the user has stopped video.
            # Race: _on_video_call_end schedules async_start_video() as a task;
            # the user may stop video before the task executes.  Without this
            # check the stale task would reset _video_stopped_by_user and call
            # mark_ready(), causing go2rtc to reconnect into a dead stream.
            if self._video_stopped_by_user and not by_user:
                _LOGGER.debug("Skipping auto-restart — video was stopped by user")
                raise RuntimeError("Video was stopped by user — not auto-restarting")

            # If the TCP connection died (120s receive-loop timeout) before the
            # health-check interval had a chance to reconnect, reconnect now so
            # we don't start a session on a dead socket and wait 30s for UDPM
            # to time out.
            if not self._client.connected:
                _LOGGER.info("Client disconnected — reconnecting before video start")
                try:
                    await self._reconnect()
                except Exception as err:
                    raise RuntimeError(f"Reconnect failed: {err}") from err

            existing = self._video_session
            if (
                not force_restart
                and existing is not None
                and existing.active is True
                and not self._video_stopped_by_user
            ):
                requested = entrance_address or (self._config.caller_address if self._config else "")
                active_target = getattr(existing, "entrance_address", None)
                if isinstance(active_target, str) and active_target and requested and active_target != requested:
                    raise VideoCallError(translation_domain=DOMAIN, translation_key="entrance_busy")
                if enable_audio and getattr(existing, "_audio_requested", True) is False:
                    await existing.async_enable_manual_audio()
                _LOGGER.debug("Reusing active HA video session for another viewer")
                return existing

            self._video_stopped_by_user = False
            if by_user and reset_recovery_budget:
                self._media_recovery_attempts = []
                self._consumer_failures = []
            await self._async_stop_video_locked()

            # Enforce the hardware settling cooldown so the physical relay is
            # not hammered and the panel has fully released the previous call
            # before a new call_init (which is what advances the selector).
            settle = RELAY_SETTLE_COOLDOWN if relay_settle is None else relay_settle
            settle_elapsed = time.monotonic() - self._last_video_stop_mono
            if settle_elapsed < settle:
                wait_time = settle - settle_elapsed
                _LOGGER.debug("Hardware relay settling cooldown: waiting %.2fs", wait_time)
                await asyncio.sleep(wait_time)
                if self._video_stopped_by_user:
                    raise RuntimeError("Video start cancelled while waiting for the panel")

            reopen_delay = self._video_reopen_after - time.monotonic()
            if reopen_delay > 0:
                _LOGGER.info("Waiting %.1fs before reopening manual-view audio", reopen_delay)
                await asyncio.sleep(reopen_delay)
                if self._video_stopped_by_user:
                    raise RuntimeError("Video start cancelled while waiting for the panel")

            # Pause the VIP listener task so it doesn't consume CTPP messages
            # meant for the video session. The CTPP channel itself stays open
            # and will be reused by the video session directly (no rename needed).
            # The listener task restarts in async_stop_video via _ensure_vip_listener.
            if self._vip_listener:
                with contextlib.suppress(Exception):
                    await self._vip_listener.stop_task()
                self._vip_listener = None

            # Outbound start: the panel answers a fresh call on its natural
            # camera (cam1). Arm the route expectation BEFORE session.start()
            # because the readiness gate awaits the first video NAL, so the
            # SSRC hook fires inside it.
            if identify_route and entrance_address is None:
                self._arm_outbound_camera_expectation()
            else:
                # Direct path: no fingerprint round. Keep the armed
                # expectation (the slot the relay was just told to route to)
                # and let the SSRC hook publish it as unverified.
                self._route_id_pending = False
                self._route_id_done = True
                self._route_confidence = "unknown"
                self._media_reestablished = False

            t0 = time.monotonic()
            _LOGGER.info("Video session starting (CTPP setup)")
            session = VideoCallSession(
                self._client,
                self._config,
                auto_timeout=auto_timeout,
                video_quality=self.config_entry.options.get(CONF_VIDEO_QUALITY, DEFAULT_VIDEO_QUALITY),
                protocol_profile=self.config_entry.options.get("protocol_profile", "6741w"),
                selector_handshake=force_restart or (not identify_route and entrance_address is None),
                entrance_address=entrance_address,
                enable_audio=enable_audio,
                audio_reoffer=getattr(self, "audio_reoffer", True),
                frame_acks=getattr(self, "frame_acks", False),
                registration_ack_ts=(self._ctpp_init_ts + _CTR_INCR_BOTH) & 0xFFFFFFFF if self._ctpp_init_ts else 0,
                on_ctpp_init=self._remember_ctpp_init,
                rtsp_server=self._rtsp_server,
                on_call_end=lambda: self._on_video_call_end(session),
                on_timeout=lambda: self._on_video_call_end(session),
                on_ring=self._on_ring_during_video,
                on_media_reestablished=self._on_media_reestablished,
            )
            session.consumer_owned = not reset_recovery_budget or (
                not by_user and getattr(existing, "consumer_owned", False) is True
            )
            # Publish the session ONLY after start() has completed its
            # readiness gate (first real NAL queued).  Publishing earlier
            # lets HA's stream worker open the RTSP URL while CTPP is
            # still negotiating — it probes a video-less stream, stalls,
            # and takes ~20 s extra to recover once real NALs finally
            # arrive.  The trade-off is a cosmetic "camera does not
            # support play stream service" error logged by Lovelace at
            # the ~2 s mark, because `stream_source()` returns None while
            # CTPP is in flight.  go2rtc's WebRTC path queries the URL
            # through a different code path and is not affected, so the
            # user-visible latency stays at ~3 s.
            try:
                await session.start()
                if stop_generation != getattr(self, "_video_stop_generation", 0):
                    await session.stop(reason="stopped during startup")
                    raise RuntimeError("Video start cancelled by a newer stop request")
                _LOGGER.info("Video session ready in %.1fs", time.monotonic() - t0)
                if self._rtsp_server and session.rtp_receiver:
                    session.rtp_receiver.attach_backchannel_queue(self._rtsp_server.backchannel_queue)
                self._video_session = session
                if session.rtp_receiver is not None:
                    # The readiness gate awaited the first video NAL, so the
                    # SSRC is already known — seed the slot tracking now and
                    # keep the hook for mid-session changes.
                    session.rtp_receiver.on_video_ssrc = self._on_video_ssrc
                    session.rtp_receiver.on_video_frame = self._on_video_frame
                    if session.rtp_receiver.video_ssrc is not None:
                        self._on_video_ssrc(session.rtp_receiver.video_ssrc)
                self._video_ready_event.set()
                # Unblock PLAY handlers that have been waiting inside the RTSP
                # server for video to actually flow.  Any stream_worker that
                # reconnected during the CTPP handshake is stalled on PLAY
                # (our server holds 200 OK until mark_ready); releasing it here
                # means it transitions straight to reading frames instead of
                # erroring on an empty stream and taking a 10 s HA backoff.
                if self._rtsp_server:
                    self._rtsp_server.mark_ready()
                await self._notify_video_state_change()
                return session
            except Exception:
                await self._ensure_vip_listener()
                raise

    async def async_ensure_video(self, entrance_address: str | None = None, enable_audio: bool = True) -> bool:
        """Reuse a matching call; a real pending ring takes priority over self-view."""
        pending = self._pending_inbound_ring
        ring_ts = getattr(self, "_pending_ring_ts", None)
        if (
            pending is not None
            and ring_ts is not None
            and (self._video_session is None or not self._video_session._inbound)
        ):
            if entrance_address is not None and entrance_address != pending:
                raise VideoCallError(translation_domain=DOMAIN, translation_key="entrance_busy")
            await self.async_start_inbound_video(pending, ring_ts)
            if self._video_session is None:
                raise VideoCallError(translation_domain=DOMAIN, translation_key="incoming_session_unavailable")
            return False
        existing = self._video_session
        if existing is not None:
            requested = entrance_address or (self._config.caller_address if self._config else "")
            active_target = getattr(existing, "entrance_address", None)
            if isinstance(active_target, str) and active_target and requested and active_target != requested:
                raise VideoCallError(translation_domain=DOMAIN, translation_key="entrance_busy")
            if enable_audio and getattr(existing, "_audio_requested", True) is False:
                await existing.async_enable_manual_audio()
            return False
        if self._video_start_lock.locked():
            async with asyncio.timeout(VIDEO_START_WAIT):
                await self._video_ready_event.wait()
            if self._video_session is None:
                raise VideoCallError(translation_domain=DOMAIN, translation_key="video_no_media")
            return await self.async_ensure_video(entrance_address, enable_audio)
        now = time.monotonic()
        failures = [at for at in getattr(self, "_consumer_failures", []) if now - at < 300]
        recoveries = [at for at in getattr(self, "_media_recovery_attempts", []) if now - at < 300]
        if len(failures) >= 3 or len(recoveries) >= 3:
            raise VideoCallError(translation_domain=DOMAIN, translation_key="media_budget_exhausted")
        try:
            await self.async_start_video(
                by_user=True, entrance_address=entrance_address, enable_audio=enable_audio, reset_recovery_budget=False
            )
        except Exception:
            self._consumer_failures = [*failures, now]
            raise
        self._consumer_failures = []
        return True

    @property
    def inbound_ring_pending(self) -> bool:
        """Return True while an unanswered doorbell ring owns the session."""
        return self._pending_inbound_ring is not None

    def _remember_ctpp_init(self, timestamp: int) -> None:
        """Retain the registration timestamp for the listener after video stops."""
        self._ctpp_init_ts = timestamp

    def _on_video_call_end(self, session: VideoCallSession | None = None) -> None:
        """Called by the current VideoCallSession when the device sends CALL_END."""
        if session is not None and session is not self._video_session:
            _LOGGER.debug("Ignoring a stale media completion")
            return
        if self._video_stopped_by_user:
            # The session ended on its own after a stop was requested: clear
            # it, or it lingers and keeps the VIP listener from coming back.
            self.config_entry.async_create_background_task(
                self.hass, self.async_stop_video(), "comelit-clear-ended-video"
            )
            return
        _LOGGER.debug("CALL_END received — scheduling session restart")
        self.config_entry.async_create_background_task(
            self.hass, self._auto_restart_video(), "comelit-auto-restart-video"
        )

    async def _auto_restart_video(self) -> None:
        """Restart video after CALL_END/timeout — but only while watched.

        Restarting unconditionally kept the camera cycling 120s sessions
        forever after every ring.  Someone actively viewing (an RTSP client
        — go2rtc holds one only while a WebRTC/stream consumer exists) gets
        seamless continuity; with no viewers the session ends cleanly and
        the VIP listener takes the CTPP channel back.

        Calls async_start_video() without by_user=True so the call is
        silently dropped if the user has stopped video in the meantime.
        RuntimeError from that path is caught here to avoid HA logging an
        unhandled task exception for a normal, expected situation.
        """
        previous = self._video_session
        if (previous is not None and getattr(previous, "_inbound", False) is True) or self.inbound_ring_pending:
            await self.async_stop_video()
            return
        watchers = self._rtsp_server.client_count if self._rtsp_server else 0
        if watchers == 0:
            _LOGGER.info("Video session ended with no viewers — not restarting")
            await self.async_stop_video()
            return
        now = time.monotonic()
        attempts = getattr(self, "_media_recovery_attempts", [])
        self._media_recovery_attempts = [at for at in attempts if now - at < 300]
        if len(self._media_recovery_attempts) >= 3:
            _LOGGER.warning("Media recovery budget exhausted; ending the failed call")
            await self.async_stop_video()
            return
        self._media_recovery_attempts.append(now)
        try:
            target = getattr(previous, "entrance_address", None)
            primary = self._config.caller_address if self._config else None
            kwargs: dict[str, Any] = {}
            if isinstance(target, str) and target and target != primary:
                kwargs["entrance_address"] = target
            if getattr(previous, "_audio_requested", True) is False:
                kwargs["enable_audio"] = False
            await self.async_start_video(**kwargs)
        except RuntimeError as err:
            _LOGGER.debug("Auto-restart skipped: %s", err)
        except Exception:
            _LOGGER.warning("Auto-restart failed", exc_info=True)

    def _on_inbound_ring(self, entrance_addr: str, ring_ts: int) -> None:
        """Called by VIP listener when device initiates a ring (PREFIX_CALL_INIT).

        Dedups device retransmits by (entrance, ring_ts), then schedules
        async_start_inbound_video as a background task so the inbound
        signaling sequence runs without blocking the VIP listener loop.
        """
        now = time.monotonic()
        key = (entrance_addr, ring_ts)
        seen = self._recent_rings.get(key)
        if seen is not None and now - seen < RING_DEDUP_WINDOW:
            _LOGGER.debug(
                "Inbound ring retransmit ignored (entrance=%s ring_ts=0x%08X)",
                entrance_addr,
                ring_ts,
            )
            return
        self._recent_rings = {k: t for k, t in self._recent_rings.items() if now - t < RING_DEDUP_WINDOW}
        self._recent_rings[key] = now
        self._last_ring_mono = now
        if access := getattr(self, "visitor_access", None):
            access.native_ring(entrance_addr, ring_ts)
        if recovery := getattr(self, "incoming_recovery", None):
            recovery.clear()
        self._inbound_answered = False
        self._pending_inbound_ring = entrance_addr
        self._pending_ring_ts = ring_ts
        _LOGGER.info("Doorbell ring (entrance=%s ring_ts=0x%08X)", entrance_addr, ring_ts)
        # Fire the ring at once: notifications must not wait ~3+ s for passive
        # video.  The camera stream follows; the image entity refreshes on the
        # later ring_snapshot push.
        self._on_push_event(
            PushEvent(
                event_type="ring",
                apt_address=entrance_addr,
                timestamp=time.time(),
            )
        )
        if (
            not self.ring_video and not self.config_entry.options.get("record_on_ring", False)
        ) or self.shared_panel_mode:
            return
        self.config_entry.async_create_background_task(
            self.hass,
            self.async_start_inbound_video(entrance_addr, ring_ts),
            "comelit-inbound-video",
        )

    def _on_ring_during_video(self, entrance_addr: str, ring_ts: int) -> None:
        """Ring forwarded by the video session's CTPP monitor (listener stopped).

        Fires the ring event without touching the running session — passive
        behavior: video keeps flowing, other stations keep ringing. Shares
        the (entrance, ring_ts) dedup with _on_inbound_ring so device
        retransmits fire at most once.
        """
        now = time.monotonic()
        key = (entrance_addr, ring_ts)
        seen = self._recent_rings.get(key)
        if seen is not None and now - seen < RING_DEDUP_WINDOW:
            return
        self._recent_rings[key] = now
        self._last_ring_mono = now
        if access := getattr(self, "visitor_access", None):
            access.native_ring(entrance_addr, ring_ts)
        if recovery := getattr(self, "incoming_recovery", None):
            recovery.clear()
        self._inbound_answered = False
        self._pending_inbound_ring = entrance_addr
        self._pending_ring_ts = ring_ts
        # Video is already flowing, so a warm frame makes the snapshot free.
        session = self._video_session
        if session is not None and session.rtp_receiver is not None:
            frame = session.rtp_receiver.latest_frame
            if frame is not None:
                self._last_ring_snapshot = frame
        _LOGGER.info("Ring during active video (entrance=%s ring_ts=0x%08X)", entrance_addr, ring_ts)
        self._on_push_event(
            PushEvent(
                event_type="ring",
                apt_address=entrance_addr,
                timestamp=time.time(),
            )
        )

    def _on_call_idle(self, addresses: list[str]) -> None:
        """Called by VIP listener on a device 0x1840/0x0000 (idle) frame.

        Fires missed_call only when the frame follows a recent unanswered
        ring and no video session is running — the same frame also arrives
        as a video-teardown tail and at CTPP init after a device reboot.
        """
        if self._video_session is not None:
            return
        if self._inbound_answered:
            return
        if self._last_ring_mono is None or time.monotonic() - self._last_ring_mono > MISSED_CALL_WINDOW:
            return
        self._last_ring_mono = None
        caller = addresses[0] if addresses else ""
        _LOGGER.info("Missed call detected (caller=%s)", caller)
        self._on_push_event(
            PushEvent(
                event_type="missed_call",
                apt_address=caller,
                timestamp=time.time(),
            )
        )

    async def async_start_inbound_video(self, entrance_addr: str, ring_ts: int) -> None:
        """Start passive video for a device-initiated ring (does not answer).

        On success, fires the ring event after video is ready so automations
        see the camera stream already flowing when the event triggers. Other
        stations keep ringing until answer_inbound() runs (Answer button).
        On failure, fires missed_call and restores the VIP listener.
        """
        if self._shutting_down or not self._config:
            return
        if self._video_start_lock.locked():
            _LOGGER.debug("Inbound: video start already in progress — skipping ring")
            return

        stop_generation = getattr(self, "_video_stop_generation", 0)
        async with self._video_start_lock:
            if not self._client:
                return
            self._video_stopped_by_user = False
            await self._async_stop_video_locked()

            if self._vip_listener:
                with contextlib.suppress(Exception):
                    await self._vip_listener.stop_task()
                self._vip_listener = None

            session = VideoCallSession(
                self._client,
                self._config,
                auto_timeout=True,
                video_quality=self.config_entry.options.get(CONF_VIDEO_QUALITY, DEFAULT_VIDEO_QUALITY),
                protocol_profile=self.config_entry.options.get("protocol_profile", "6741w"),
                frame_acks=getattr(self, "frame_acks", False),
                registration_ack_ts=(self._ctpp_init_ts + _CTR_INCR_BOTH) & 0xFFFFFFFF if self._ctpp_init_ts else 0,
                on_ctpp_init=self._remember_ctpp_init,
                rtsp_server=self._rtsp_server,
                on_call_end=lambda: self._on_video_call_end(session),
                on_timeout=lambda: self._on_video_call_end(session),
                on_ring=self._on_ring_during_video,
                on_release=lambda cause: self._on_inbound_released(cause, session),
                on_media_reestablished=self._on_media_reestablished,
            )
            self._starting_inbound_session = session
            try:
                renewal_ack_ts = (self._ctpp_init_ts + _CTR_INCR_BOTH) & 0xFFFFFFFF
                await session.start_inbound(entrance_addr, ring_ts, renewal_ack_ts=renewal_ack_ts)
                if stop_generation != getattr(self, "_video_stop_generation", 0):
                    await session.stop(reason="stopped during inbound startup")
                    await self._ensure_vip_listener()
                    return
            except Exception:
                _LOGGER.warning("Inbound call answer failed", exc_info=True)
                # This path fires its own missed_call — clear the ring
                # recency so a later device idle frame doesn't double-fire.
                self._last_ring_mono = None
                self._on_push_event(
                    PushEvent(
                        event_type="missed_call",
                        apt_address=entrance_addr,
                        timestamp=time.time(),
                    )
                )
                await self._ensure_vip_listener()
                return

            finally:
                self._starting_inbound_session = None

            if self._rtsp_server and session.rtp_receiver:
                session.rtp_receiver.attach_backchannel_queue(self._rtsp_server.backchannel_queue)
            self._video_session = session
            self._video_ready_event.set()
            if self._rtsp_server:
                self._rtsp_server.mark_ready()
            await self._notify_video_state_change()
            self._pending_inbound_ring = entrance_addr
            if session.rtp_receiver is not None:
                self.config_entry.async_create_background_task(
                    self.hass, self._capture_ring_snapshot(session, entrance_addr), "comelit-ring-snapshot"
                )
            if self.config_entry.options.get("record_on_ring", False):
                self.config_entry.async_create_background_task(
                    self.hass,
                    self.clip_recorder.record(
                        duration=int(self.config_entry.options.get("ring_clip_duration", 15)),
                        audio=bool(self.config_entry.options.get("record_audio", False)),
                        session=session,
                    ),
                    "comelit-ring-clip",
                )
            _LOGGER.info("Inbound video ready (entrance=%s)", entrance_addr)

    async def _capture_ring_snapshot(self, session: VideoCallSession, entrance: str) -> None:
        receiver = session.rtp_receiver
        if receiver is None:
            return
        initial = receiver.latest_frame
        if initial is None:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(2.0):
                    initial = await receiver.get_jpeg_frame()

        def publish(frame: bytes, score: float) -> None:
            self._last_ring_snapshot = frame
            self._on_push_event(PushEvent(event_type="ring_snapshot", apt_address=entrance, timestamp=time.time()))

        await capture_best_frame(
            lambda: receiver.latest_frame or initial, lambda: self._video_session is session and session.active, publish
        )

    def _ring_recent(self) -> bool:
        """True when a ring arrived within the missed-call window."""
        return self._last_ring_mono is not None and time.monotonic() - self._last_ring_mono <= MISSED_CALL_WINDOW

    async def _hangup_after_door_open(self) -> None:
        """Hang up a call answered only to open the door, unless someone is watching."""
        await asyncio.sleep(DOOR_ANSWER_HANGUP_DELAY)
        if self._rtsp_server is not None and self._rtsp_server.client_count > 0:
            _LOGGER.debug("Door opened in an answered ring; camera is watched — keeping the call")
            return
        self.request_video_stop()
        await self.async_stop_video()

    async def async_answer_inbound(self, wait_audio: bool = True) -> bool:
        """Answer after pending signaling, or enable audio for a manual view."""
        async with self._video_start_lock:
            pass
        pending = self._pending_inbound_ring
        if self._video_session is None or (pending is not None and not self._video_session._inbound):
            if pending is not None and getattr(self, "_pending_ring_ts", None) is not None:
                await self.async_start_inbound_video(pending, self._pending_ring_ts)
            else:
                await self.async_start_video(by_user=True)
                return True
        async with self._answer_lock:
            if self._inbound_answered:
                return True
            session = self._video_session
            if session is None or not session.active:
                return False
            accepted = await session.answer_inbound(wait_audio=wait_audio)
            if accepted:
                if recovery := getattr(self, "incoming_recovery", None):
                    recovery.clear()
                self._inbound_answered = True
                self._pending_inbound_ring = None
            return bool(accepted)

    def _on_inbound_released(self, cause: int, session: VideoCallSession | None = None) -> None:
        """The device ended the ring's call (RELEASE): stop the passive session.

        Cause 10 means another receiver (wall monitor, phone, Homebridge)
        answered: that is not a missed call.
        """
        if (
            session is not None
            and session is not self._video_session
            and session is not getattr(self, "_starting_inbound_session", None)
        ):
            return
        if cause == 10 and not self._inbound_answered:
            _LOGGER.info("Ring answered by another receiver")
            self._pending_inbound_ring = None
            self._last_ring_mono = None
        self.request_video_stop()
        self.config_entry.async_create_background_task(
            self.hass, self._stop_after_release(session), "comelit-inbound-released"
        )

    async def _stop_after_release(self, session: VideoCallSession | None = None) -> None:
        """Stop the released ring's session once it has finished starting.

        The RELEASE can arrive while async_start_inbound_video still holds the
        start lock and has not published the session yet (e.g. a HomeKit view
        answered within seconds); stopping then would find nothing and leave
        the session behind.  Wait for the start to finish, then stop, and make
        sure the VIP listener is back.
        """
        if session is None:
            async with self._video_start_lock:
                pass
            await self.async_stop_video()
        else:
            async with self._video_start_lock:
                if self._video_session is session:
                    await self._async_stop_video_locked()
        await self._ensure_vip_listener()

    async def _register_go2rtc_stream(self) -> None:
        """Register our RTSP stream with go2rtc, enabling backchannel support.

        Talks to HA's own go2rtc (see `go2rtc_endpoint`).  Failures are
        logged at debug level and do not block setup — the integration still
        works without go2rtc (RTSP/HLS only, no WebRTC).
        """
        if not self._rtsp_url:
            return
        name = f"comelit_intercom_{self.config_entry.entry_id}"
        # Bare URL — go2rtc negotiates the backchannel itself via the
        # `Require: ...backchannel` header on DESCRIBE; the old #backchannel=1
        # source flag is unnecessary with that negotiation in place.
        src = self._rtsp_url
        try:
            session, base_url = go2rtc_endpoint(self.hass)
            async with session.put(
                f"{base_url}/api/streams",
                params={"name": name, "src": src},
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status >= 400:
                    # e.g. 401 when go2rtc's API has auth configured — a
                    # static entry in go2rtc.yaml then has to provide the
                    # stream; say so instead of logging false success.
                    _LOGGER.warning(
                        "go2rtc stream registration failed (HTTP %d) — add a static entry '%s: %s' to go2rtc.yaml",
                        resp.status,
                        name,
                        src,
                    )
                else:
                    _LOGGER.debug("Registered go2rtc stream: %s -> %s", name, src)
        except Exception:
            _LOGGER.debug("go2rtc unavailable — backchannel inactive (RTSP/HLS still works)", exc_info=True)

    async def _deregister_go2rtc_stream(self) -> None:
        """Remove our stream registration from go2rtc on shutdown."""
        name = f"comelit_intercom_{self.config_entry.entry_id}"
        with contextlib.suppress(Exception):
            session, base_url = go2rtc_endpoint(self.hass)
            async with session.delete(
                f"{base_url}/api/streams",
                params={"name": name},
                timeout=aiohttp.ClientTimeout(total=5),
            ):
                pass
            _LOGGER.debug("Deregistered go2rtc stream: %s", name)

    @property
    def last_ring_snapshot(self) -> bytes | None:
        """Return the JPEG snapshot from the most recent inbound ring."""
        return self._last_ring_snapshot

    @property
    def video_stopped_by_user(self) -> bool:
        """Return True if the user explicitly stopped video (not CALL_END)."""
        return self._video_stopped_by_user

    def request_video_stop(self) -> None:
        """Mark that the user explicitly requested video to stop."""
        if access := getattr(self, "visitor_access", None):
            access.cancel()
        self._video_stopped_by_user = True
        self._video_stop_generation = getattr(self, "_video_stop_generation", 0) + 1
        recovery = getattr(self, "incoming_recovery", None)
        if recovery is not None:
            recovery.clear()

    def _start_keepalive(self) -> None:
        """Start the keepalive and registration-lease tasks (cancels previous ones)."""
        self._cancel_keepalive()
        self._keepalive_task = asyncio.create_task(self._keepalive_loop())
        if self.config_entry.options.get(CONF_ENABLE_NOTIFICATIONS, True):
            self._lease_task = asyncio.create_task(self._lease_loop())

    def _cancel_keepalive(self) -> None:
        """Cancel the keepalive and lease tasks if running."""
        if self._keepalive_task and not self._keepalive_task.done():
            self._keepalive_task.cancel()
        self._keepalive_task = None
        if self._lease_task and not self._lease_task.done():
            self._lease_task.cancel()
        self._lease_task = None

    def _lease_idle(self) -> bool:
        """True when only the VIP listener uses the CTPP channel (no call/video)."""
        return self._vip_listener is not None and self._video_session is None and not self._video_start_lock.locked()

    async def _lease_loop(self) -> None:
        """Keep the device's call registration alive while idle.

        Every LEASE_REFRESH_INTERVAL the REGISTER is re-sent in place on the
        shared CTPP channel (the running listener ACKs the device's answers).
        Once the connection is LEASE_RECYCLE_AFTER old, it is rebuilt from
        scratch in a separate task.  Both wait while a call or video holds the
        CTPP channel -- those re-register on their own.
        """
        while True:
            await asyncio.sleep(LEASE_REFRESH_INTERVAL)
            client = self._client
            config = self._config
            if client is None or not client.connected or config is None:
                return
            if not self._lease_idle():
                continue
            if time.monotonic() - self._connected_mono >= LEASE_RECYCLE_AFTER:
                _LOGGER.debug("Registration lease: recycling the connection")
                self.config_entry.async_create_background_task(
                    self.hass, self._recycle_connection(), "comelit-lease-recycle"
                )
                return
            ctpp = client.get_channel("CTPP")
            if ctpp is None:
                continue
            ts = int(time.time()) & 0xFFFFFFFF
            try:
                await ctpp_reregister(client, ctpp, config.apt_address, config.apt_subaddress, ts)
                self._ctpp_init_ts = ts
                _LOGGER.debug("Registration lease refreshed (ts=0x%08X)", ts)
            except Exception:
                _LOGGER.debug("Registration lease refresh failed", exc_info=True)

    async def _recycle_connection(self) -> None:
        """Rebuild the connection for a fresh registration, unless a call is active."""
        async with self._video_start_lock:
            if self._video_session is not None or self._client is None:
                # A call/video started meanwhile; try again on the next lease.
                self._start_keepalive()
                return
            try:
                await self._reconnect()
            except Exception:
                _LOGGER.warning("Registration lease recycle failed -- health check will retry", exc_info=True)

    async def _keepalive_loop(self) -> None:
        """Send a periodic push-info probe to keep the TCP connection alive.

        The Comelit device sleeps when idle and stops sending TCP traffic.
        Without this probe, the receive-loop 120s timeout fires and triggers
        a full reconnect cycle.  Re-sending push-info every 90s causes the
        device to respond with a JSON ACK, resetting the idle timer.

        If the device is genuinely unreachable (half-open socket), send_json
        raises within 10s (ProtocolError timeout) — the receive-loop will
        also detect the dead connection shortly after and trigger reconnect.
        """
        KEEPALIVE_INTERVAL = 90
        KEEPALIVE_TIMEOUT = 10.0

        while True:
            await asyncio.sleep(KEEPALIVE_INTERVAL)
            if not self._client or not self._client.connected:
                return
            if not self._config:
                return
            try:
                last_received = self._client.last_received_at
                if isinstance(last_received, (int, float)) and time.monotonic() - last_received < 60:
                    continue
                self._last_push_probe_at = time.monotonic()
                if self._video_session is not None:
                    self._video_session._note("push_probe")
                await asyncio.wait_for(
                    send_push_keepalive(self._client, self._config),
                    timeout=KEEPALIVE_TIMEOUT,
                )
                _LOGGER.debug("Keepalive OK")
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.debug("Keepalive failed — connection may be dead", exc_info=True)
                # Don't force-reconnect here; the receive-loop will detect the
                # dead socket and set client.connected = False within seconds,
                # which the coordinator's health-check will pick up.

    async def async_refresh_idle_registration(self) -> str:
        """Refresh registration under the start lock, preserving the running reader."""
        if not self._client or not self._config or self._shutting_down:
            return "unavailable"
        if not self._client.connected:
            await self._reconnect()
            return "reconnected"
        if not self._vip_listener or not self._vip_listener.is_running:
            await self._ensure_vip_listener()
            return "listener_restored"
        channel = self._client.get_channel("CTPP")
        if channel is None:
            return "unavailable"
        timestamp = int(time.time()) & 0xFFFFFFFF
        await ctpp_reregister(self._client, channel, self._config.apt_address, self._config.apt_subaddress, timestamp)
        self._ctpp_init_ts = timestamp
        return "reregistered"

    async def _ensure_vip_listener(self) -> None:
        """Start VIP listener if enabled and not already running.

        An open channel can still be in the previous call's state. Register
        again before returning it to notification duty, and give the new
        listener the same timestamp used by that registration.
        """
        if self._shutting_down or not self._config or not self._client:
            return
        if not self.config_entry.options.get(CONF_ENABLE_NOTIFICATIONS, True):
            return
        if self._vip_listener and self._vip_listener.is_running:
            return
        try:
            if self._vip_listener:
                _LOGGER.warning("VIP listener stopped or channel closed — restoring HA's registration")
                await self._vip_listener.stop()
                self._vip_listener = None
            ctpp = self._client.get_channel("CTPP")
            if ctpp is None or not ctpp.is_open:
                await self._open_ctpp_channels(self._client, self._config)
            else:
                ts = int(time.time()) & 0xFFFFFFFF
                await ctpp_register(
                    self._client,
                    ctpp,
                    self._config.apt_address,
                    self._config.apt_subaddress,
                    f"{self._config.apt_address}{self._config.apt_subaddress}",
                    ts,
                )
                self._remember_ctpp_init(ts)
                _LOGGER.info("VIP registration restored on existing CTPP channel")
            vip = VipEventListener(
                self._client,
                self._config,
                self._on_push_event,
                init_ts=self._ctpp_init_ts,
                on_inbound_ring=self._on_inbound_ring,
                on_call_idle=self._on_call_idle,
            )
            await vip.start()
            self._vip_listener = vip
            _LOGGER.debug("VIP event listener restarted")
        except Exception:
            _LOGGER.warning("Failed to restart VIP listener", exc_info=True)

    async def async_stop_video(self) -> None:
        """Serialize teardown with startup and listener repair for HA's identity."""
        async with self._video_start_lock:
            await self._async_stop_video_locked(restore_listener=True)

    async def _async_stop_video_locked(self, *, restore_listener: bool = False) -> None:
        """Stop the active video call session while holding the lifecycle lock.

        Snapshots _video_session and clears it immediately so a concurrent
        async_stop_video call can't also try to stop the same session
        (previous behaviour raced and crashed with AttributeError when the
        first stop cleared the attribute while the second was awaiting a
        stop-callback).
        """
        session = self._video_session
        if session is None:
            return
        self._video_session = None
        self._video_ready_event.clear()

        # Outcome-based missed call: a passive inbound session is ending and
        # the Answer button was never pressed — the call was missed. Fires
        # here because every session teardown path (timeout, auto-restart,
        # user stop, replacement by a new ring) funnels through this method.
        pending = self._pending_inbound_ring
        self._pending_inbound_ring = None
        if pending is not None and not self._inbound_answered:
            _LOGGER.info("Missed call: passive session ended unanswered (caller=%s)", pending)
            self._on_push_event(
                PushEvent(
                    event_type="missed_call",
                    apt_address=pending,
                    timestamp=time.time(),
                )
            )

        # Tear HA's Stream worker down gracefully FIRST, before any
        # forced RTSP client disconnect.  Stream.stop() joins the
        # worker thread, so its container closes cleanly; without
        # this, disconnect_clients() triggers an EOF mid-read and
        # HA logs "Stream ended; no additional packets" plus a 10 s
        # backoff before the next Start can recover.
        for cb in list(self._on_stop_video):
            try:
                await cb()
            except Exception:
                _LOGGER.exception("Error in stop-video callback")

        await session.stop(reason="user stopped")
        # Remember when the panel was last released so the next start can
        # respect the hardware settling cooldown (the relay needs the call
        # fully torn down before a new call advances it).
        self._last_video_stop_mono = time.monotonic()
        if session.manual_audio_used is True:
            # Rapid reopen accepted signaling but yielded no audio on the
            # tested MT-6741W; the 20-second interval passed live validation.
            self._video_reopen_after = time.monotonic() + MANUAL_AUDIO_REOPEN_DELAY
        # Block future PLAYs until the next session is ready, and
        # kick any remaining RTSP clients (e.g. go2rtc) so they
        # reconnect fresh against a stream that already has video.
        if self._rtsp_server:
            self._rtsp_server.mark_not_ready()
            self._rtsp_server.disconnect_clients()
        # Restart VIP listener now that video released the CTPP slot.
        # Internal replacement starts media immediately; external teardown
        # restores reception before releasing the lifecycle lock.
        if restore_listener:
            await self._ensure_vip_listener()
        await self._notify_video_state_change()

    @property
    def video_session(self) -> VideoCallSession | None:
        """Return the active video call session, if any."""
        return self._video_session

    def _on_client_disconnect(self) -> None:
        """Called by the TCP client when the connection drops unexpectedly.

        Schedules an immediate coordinator refresh so _async_update_data runs
        within milliseconds and triggers reconnect, instead of waiting for the
        next 30-second polling interval.
        """
        if self._client is None:
            return  # already shut down
        if not self._connection_lost:
            _LOGGER.warning("Comelit device disconnected — attempting reconnect")
            self._connection_lost = True
        self.config_entry.async_create_background_task(
            self.hass, self.async_request_refresh(), "comelit-reconnect-refresh"
        )

    async def _repair_vip_listener(self) -> None:
        """Bring the VIP listener back if it is missing while no call holds CTPP.

        Without the listener there are no rings, and the lease loop pauses too
        (it waits for an idle listener), so nothing else would restore it.
        """
        if not self.config_entry.options.get(CONF_ENABLE_NOTIFICATIONS, True):
            return
        if self._vip_listener is not None or self._video_start_lock.locked() or not self._client or not self._config:
            return
        session = self._video_session
        if session is not None and session.active:
            return
        _LOGGER.warning("VIP listener was not running — restoring it")
        if session is not None:
            await self.async_stop_video()  # clears the ended session, restarts the listener
        await self._ensure_vip_listener()
        ctpp = self._client.get_channel("CTPP") if self._client else None
        if self._vip_listener is not None and ctpp is not None:
            ts = int(time.time()) & 0xFFFFFFFF
            with contextlib.suppress(Exception):
                await ctpp_reregister(self._client, ctpp, self._config.apt_address, self._config.apt_subaddress, ts)
                self._ctpp_init_ts = ts

    async def _async_update_data(self) -> DeviceConfig:
        """Health-check the connection; reconnect if needed."""
        if self._client and self._client.connected and self._config:
            await self._repair_vip_listener()
            return self._config

        # Connection lost or no config — attempt reconnect.
        # One-shot warning: _on_client_disconnect may have already fired it;
        # set the flag here too for cases where the socket died silently.
        if not self._connection_lost:
            _LOGGER.warning("Comelit device disconnected, attempting reconnect")
            self._connection_lost = True

        try:
            async with self._video_start_lock:
                # A foreground start may have reconnected while this refresh
                # waited. Never register a second TCP client under HA's identity.
                if not (self._client and self._client.connected and self._config):
                    await self._reconnect()
        except AuthenticationError as err:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                "auth_failed",
                is_fixable=False,
                is_persistent=True,
                severity=ir.IssueSeverity.ERROR,
                translation_key="auth_failed",
                translation_placeholders={"name": self.device_name},
            )
            raise ConfigEntryAuthFailed("Authentication failed — update the token") from err
        except Exception as err:
            raise UpdateFailed(f"Reconnect failed: {err}") from err

        # _reconnect() repopulates _config or raises; a None here would be a
        # logic error rather than a runtime condition.
        if self._config is None:
            raise UpdateFailed("Reconnect completed without a device configuration")
        return self._config


type ComelitLocalConfigEntry = ConfigEntry[ComelitLocalCoordinator]
