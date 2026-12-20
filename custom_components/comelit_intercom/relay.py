"""Standard coturn REST credentials for this entry's private relay secret."""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from webrtc_models import RTCIceServer

if TYPE_CHECKING:
    from collections.abc import Mapping

CONF_TURN_SERVER = "turn_server"
CONF_TURN_SECRET = "turn_shared_secret"
TURN_CREDENTIAL_TTL = 600


def validate_turn_server(value: str) -> str:
    """Require a certificate-verified TLS/TCP TURN endpoint, without URL secrets."""
    value = value.strip()
    parsed = urlsplit(value)
    address = urlsplit("//" + parsed.path)
    if (
        parsed.scheme != "turns"
        or not address.hostname
        or address.username is not None
        or address.password is not None
        or address.path
        or parsed.fragment
        or parse_qs(parsed.query) != {"transport": ["tcp"]}
    ):
        raise ValueError("Invalid TLS TURN endpoint")
    if address.port is not None and not 1 <= address.port <= 65535:
        raise ValueError("Invalid TLS TURN port")
    return value


def turn_ice_server(options: Mapping[str, Any], namespace: str) -> RTCIceServer | None:
    """Issue a short-lived credential; the shared secret never reaches a client."""
    server, secret = options.get(CONF_TURN_SERVER), options.get(CONF_TURN_SECRET)
    if not isinstance(server, str) or not server or not isinstance(secret, str) or not secret:
        return None
    server = validate_turn_server(server)
    username = f"{int(time.time()) + TURN_CREDENTIAL_TTL}:{namespace}"
    # This is coturn's established TURN REST authentication format.
    credential = base64.b64encode(hmac.digest(secret.encode(), username.encode(), hashlib.sha1)).decode()
    return RTCIceServer(urls=[server], username=username, credential=credential)
