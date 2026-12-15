"""Constants for the Comelit Local integration."""

DOMAIN = "comelit_intercom"
MANUFACTURER = "Comelit"
MODEL = "ICONA Bridge"

CONF_HTTP_PORT = "http_port"
CONF_ENABLE_NOTIFICATIONS = "enable_notifications"
# User-facing labels for the entrance panel's two cameras. The panel routes
# two physical cameras (and the door strike) through a selector relay that
# advances on every new call; which camera shows which door depends on the
# relay's position, so labels are left to the user to configure.
CONF_CAMERA_LABEL_1 = "camera_1_label"
CONF_CAMERA_LABEL_2 = "camera_2_label"
DEFAULT_CAMERA_LABEL_1 = "Camera 1"
DEFAULT_CAMERA_LABEL_2 = "Camera 2"

# Optional override of the subaddress the panel reports for our apartment.
# The panel's own value (4 on the field install) identifies the indoor unit
# and never advances the entrance selector; the mobile-app identity (1) does.
# Empty/absent keeps the panel value.
CONF_APT_SUBADDRESS = "apt_subaddress"
CONF_VIDEO_QUALITY = "video_quality"
DEFAULT_VIDEO_QUALITY = "compatible"
CONF_MICROPHONE_GAIN = "microphone_gain"
DEFAULT_MICROPHONE_GAIN = "1"
MICROPHONE_GAIN_PROFILES = {
    "1": "Original (0 dB)",
    "1.2589254117941673": "+2 dB",
    "1.5": "+3.5 dB",
    "1.5848931924611136": "+4 dB",
    "2": "+6 dB",
    "2.51188643150958": "+8 dB",
    "3": "+9.5 dB",
}
# Requested device resolutions; actual output depends on the panel/firmware.
# Compatible preserves the captured 800x480 outbound / 320x240 inbound flow.
VIDEO_QUALITY_PROFILES = {
    "compatible": "Compatible (800x480 / inbound 320x240)",
    "480p": "800x480 (all calls)",
    "high": "Maximum (1024x608, 25 fps)",
}
# Opt-in: create a dedicated device user instead of reusing an existing token.
CONF_CREATE_USER = "create_dedicated_user"

DEFAULT_PORT = 64100
DEFAULT_HTTP_PORT = 8080

# Home Assistant's go2rtc integration publishes its connection in
# hass.data[GO2RTC_DOMAIN]; the fallback URL is only used when that
# integration is not set up (e.g. a Core install talking to a standalone
# go2rtc on its default port).
GO2RTC_DOMAIN = "go2rtc"
GO2RTC_FALLBACK_URL = "http://127.0.0.1:1984"

# Increment applied to our CTPP init timestamp to derive registration-renewal
# ACK timestamps.  PCAP-verified on the 6701W (firmware 2.x).  Community notes
# for other Comelit models report the same value for the 6742W, and one source
# claims 0x01000000 for the 6701W — not what this device does.  Parameterised
# here so a differing firmware can be accommodated without hunting literals.
# Distinct from video_call.py's _CTR_INCR_* call-counter arithmetic, which
# happens to share this value but means something else.
RENEWAL_ACK_INCREMENT = 0x01010000

# Video config sent to the device via encode_video_config().
VIDEO_WIDTH = 800
VIDEO_HEIGHT = 480
VIDEO_FPS = 16

INTEGRATION_VERSION = "2.0.0b7"
CONF_DEVICE_ID = "device_id"
CONF_SHARED_PANEL = "shared_panel_mode"
CONF_RING_VIDEO = "ring_video"
CONF_DOOR_STRATEGY = "door_strategy"

DEFAULT_STILL_PREVIEW_INTERVAL = 30.0
MIN_STILL_PREVIEW_INTERVAL = 0.0
MAX_STILL_PREVIEW_INTERVAL = 180.0
STILL_PREVIEW_INTERVAL_STEP = 0.5
