"""Hide a guest's identifying fields and mark them so the dashboard can blur them.

Each letter and digit becomes #, so the real value never leaves the server. Dots, colons and
spaces stay, so an address still has the shape of an address. A word joiner in front marks the
value, and the dashboard blurs what it marks so a guest can see that something is hidden.
Empty values stay empty. State and country on a saved place stay readable. The city is hidden.

Values also turn up inside sentences: an issue title such as "Possible evil twin <SSID> on <BSSID>", a log
message, a test name. So every other string a guest receives is searched too: MAC addresses (BSSIDs, clients),
private addresses and the agents' own public addresses, and the names this installation knows (Wi-Fi networks seen
lately, the agents' own network and place). Only those parts become #, so the sentence still reads.
"""

from __future__ import annotations

import ipaddress
import json
import re
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID

from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from app.models import UserRole

# Path markings that name a traffic class. Dropped rather than shown.
_DROP = {"tos", "dscp", "dscp_seen"}

# Present values are hashed and marked for the dashboard to blur. Empty values stay empty so
# "not set yet" does not look like a hidden address.
BLUR = "\u2060"
_MASK = {
    "public_ip",
    "lan_ip",
    "ip",
    "observed_ip",
    "tunnel_address",
    "wireless_tunnel_address",
    "wg_address",
    "wg_wireless_address",
    "hostname",
    "isp",
    "location",
    "location_label",
    "region",
    "country",
    "latitude",
    "longitude",
    "ssid",
    "bssid",
    "link_ssid",
    "link_bssid",
    "probed_ssids",
    "mac",
    "client_mac",
    "wired_iface",
    "wifi_link_iface",
    "wifi_radio_iface",
    "host",
    "rdns",
    "asn",
    "origin_asn",
    "asn_label",
    "trusted_bssids",
    "as_name",
    "biggest_step_name",
    "prefix",
    "vendor",
    "text",
}

# These stay unique inside one response so a list of networks does not collapse
# into a single row, without sending the real address.
_ID_KEYS = {"bssid", "mac", "client_mac", "asn", "origin_asn"}


# The probe's own state, country, and pin stay readable. The city is marked and blurred.
_PROBE_PLACE = {"region", "country", "latitude", "longitude"}


@dataclass(frozen=True)
class Known:
    """What to look for inside a guest's text, besides the patterns: names and addresses from this installation."""

    names: re.Pattern | None = None
    addresses: frozenset[str] = frozenset()


_known_var: ContextVar[Known | None] = ContextVar("guest_known", default=None)

_MAC_IN_TEXT = re.compile(r"(?<![0-9A-Fa-f])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f])")
_IPV4_IN_TEXT = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_SHARED = ipaddress.ip_network("100.64.0.0/10")
# A name shorter than this would match ordinary words.
_MIN_NAME = 3


def redact(value, role: UserRole, known: Known | None = None):
    if role != UserRole.guest:
        return value
    token = _known_var.set(known)
    try:
        return _scrub(value, {})
    finally:
        _known_var.reset(token)


def scrub_text(text: str, known: Known | None = None) -> str:
    """Replace the identifying parts of a sentence with #: MACs, private or known addresses, known names."""
    out = _MAC_IN_TEXT.sub(lambda match: _hashed(match.group()), text)

    def address(match: re.Match) -> str:
        value = match.group()
        try:
            parsed = ipaddress.ip_address(value)
        except ValueError:
            return value
        hidden = parsed.is_private or parsed.is_link_local or parsed in _SHARED
        if hidden or (known is not None and value in known.addresses):
            return _hashed(value)
        return value

    out = _IPV4_IN_TEXT.sub(address, out)
    if known is not None and known.names is not None:
        out = known.names.sub(lambda match: _hashed(match.group()), out)
    return out


def _hashed(text: str) -> str:
    return "".join("#" if char.isalnum() else char for char in text)


_KNOWN_TTL_SECONDS = 60.0
_KNOWN_MAX_NAMES = 5000
_known_cache: tuple[float, Known] = (float("-inf"), Known())
_known_lock = threading.Lock()
# Held while the names are read. A guest page sends many requests at once; without this each of them read the scans.
_known_refresh = threading.Lock()
# Every network name ever scanned, found by jumping from one to the next through ix_wifi_observations_ssid. Plain
# DISTINCT reads the whole table (3.6 seconds on 6.9 million rows). Postgres 16 does not make these jumps itself.
_SCANNED_NAMES_SQL = """
WITH RECURSIVE names AS (
    (SELECT ssid FROM wifi_observations ORDER BY ssid LIMIT 1)
    UNION ALL
    SELECT (SELECT w.ssid FROM wifi_observations w WHERE w.ssid > names.ssid ORDER BY w.ssid LIMIT 1)
    FROM names WHERE names.ssid IS NOT NULL
)
SELECT ssid FROM names WHERE ssid IS NOT NULL LIMIT :max_names
"""


def known_identifiers() -> Known:
    """Names and addresses to find in a guest's text, read from the database at most once a minute."""
    found = _fresh_known()
    if found is not None:
        return found
    with _known_refresh:
        return _fresh_known() or _read_known()


def _fresh_known() -> Known | None:
    with _known_lock:
        read_at, found = _known_cache
    return found if time.monotonic() - read_at < _KNOWN_TTL_SECONDS else None


def _read_known() -> Known:
    global _known_cache
    now = time.monotonic()
    from sqlalchemy import select, text

    from app.db import SessionLocal
    from app.models import ApInventory, Monitor

    names: set[str] = set()
    addresses: set[str] = set()
    with SessionLocal() as db:
        names.update(db.scalars(text(_SCANNED_NAMES_SQL), {"max_names": _KNOWN_MAX_NAMES}).all())
        for row in db.execute(select(Monitor.link_ssid, Monitor.location_label, Monitor.public_ip, Monitor.lan_ip)).all():
            names.update(item for item in (row.link_ssid, row.location_label) if item)
            addresses.update(item for item in (row.public_ip, row.lan_ip) if item)
        names.update(db.scalars(select(ApInventory.label).where(ApInventory.label != "")).all())
    usable = sorted({name.strip() for name in names if name and len(name.strip()) >= _MIN_NAME}, key=len, reverse=True)
    pattern = (
        re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(re.escape(name) for name in usable) + r")(?![A-Za-z0-9])")
        if usable
        else None
    )
    found = Known(names=pattern, addresses=frozenset(addresses))
    with _known_lock:
        _known_cache = (now, found)
    return found


def _scrub(value, ids: dict):
    if isinstance(value, dict):
        # In Path View, only the source (home/LAN) IP address is hidden for guests;
        # public hops, ASNs, prefixes, reverse DNS, and BGP path details stay visible.
        if "hops" in value and "groups" in value and "bgp" in value:
            return _scrub_path_trace(value, ids)
        cleaned = {}
        token = None
        probe = "monitor_id" in value and ("location_label" in value or "latitude" in value)
        # A saved place: blur the city, leave the state and country readable.
        # A guest visitor's region and country have no location_label, so they stay marked.
        saved_place = "location_label" in value
        for key, item in value.items():
            if key in _DROP:
                continue
            if key in {"name", "label"} and any(marker in value for marker in ("asn", "bssid", "ssid")):
                cleaned[key] = _masked(item, ids)
                continue
            if saved_place and key in {"region", "country"}:
                cleaned[key] = item
                continue
            if key in _PROBE_PLACE and probe:
                cleaned[key] = _scrub(item, ids)
                continue
            if key in _MASK:
                cleaned[key] = _masked(item, ids)
                if key in _ID_KEYS and item not in (None, "") and not isinstance(item, (list, dict)):
                    token = token or _token(ids, item)
            else:
                cleaned[key] = _scrub(item, ids)
        if token:
            cleaned["anon_key"] = token
        return cleaned
    if isinstance(value, list):
        return [_scrub(item, ids) for item in value]
    if isinstance(value, str):
        return scrub_text(value, _known_var.get())
    return value


def _scrub_path_trace(trace: dict, ids: dict) -> dict:
    cleaned = dict(trace)
    hops = []
    for index, hop in enumerate(trace.get("hops") or []):
        if isinstance(hop, dict):
            hop_copy = dict(hop)
            if hop_copy.get("role") == "home" or index == 0:
                hop_copy["ip"] = _masked(hop_copy.get("ip"), ids)
                hop_copy["rdns"] = _masked(hop_copy.get("rdns"), ids)
            hops.append(hop_copy)
        else:
            hops.append(hop)
    cleaned["hops"] = hops
    return cleaned


def _masked(value, ids: dict):
    if value is None or value == "":
        return value
    if isinstance(value, list):
        return [_masked(item, ids) for item in value]
    if isinstance(value, dict):
        return _scrub(value, ids)
    return _conceal(value)


def _conceal(value) -> str:
    """Swap each letter or digit for #, keep dots, colons and spaces, and mark it for the blur."""
    return BLUR + "".join("#" if char.isalnum() else char for char in str(value))


def _token(ids: dict, value) -> str:
    text = str(value)
    token = ids.get(text)
    if token is None:
        token = f"a{len(ids) + 1}"
        ids[text] = token
    return token


# Whether a user is a guest, remembered briefly so most requests never touch the database.
_GUEST_TTL_SECONDS = 15.0
_GUEST_CACHE_MAX = 1000
_guest_cache: dict[UUID, tuple[float, bool]] = {}
_guest_cache_lock = threading.Lock()


def _user_is_guest(user_id: UUID) -> bool:
    from app.db import SessionLocal
    from app.models import User

    now = time.monotonic()
    with _guest_cache_lock:
        hit = _guest_cache.get(user_id)
    if hit is not None and now - hit[0] < _GUEST_TTL_SECONDS:
        return hit[1]
    with SessionLocal() as db:
        user = db.get(User, user_id)
    result = user is not None and user.is_active and user.role == UserRole.guest
    with _guest_cache_lock:
        if len(_guest_cache) >= _GUEST_CACHE_MAX:
            _guest_cache.clear()
        _guest_cache[user_id] = (now, result)
    return result


def _request_is_guest(request: Request) -> bool:
    from app.auth import _serializer
    from app.config import get_settings

    settings = get_settings()
    token = request.cookies.get(settings.session_cookie_name)
    if not token:
        return False
    try:
        data = _serializer(settings).loads(token, max_age=settings.session_max_age)
        user_id = UUID(data["uid"])
    except Exception:
        return False
    return _user_is_guest(user_id)


async def _single_body(body: bytes):
    yield body


class GuestAnonymizeMiddleware(BaseHTTPMiddleware):
    """Replace identifying fields in every JSON body a guest session receives.

    The middleware hands back a stream, not the original response object, so the
    bytes have to be read from that stream. Replacing ``response.body`` never
    reaches the browser.
    """

    async def dispatch(self, request: Request, call_next):
        # Decide before the endpoint runs. Doing it afterwards opened a second pooled connection
        # while the endpoint still held its own, and under load every connection was held by a
        # request waiting for another one. The lookup runs off the event loop for the same reason.
        is_guest = await run_in_threadpool(_request_is_guest, request)
        known = await run_in_threadpool(known_identifiers) if is_guest else None
        response = await call_next(request)
        if not is_guest:
            return response
        content_type = response.headers.get("content-type", "")
        if "application/json" not in content_type:
            return response
        chunks: list[bytes] = []
        async for chunk in response.body_iterator:
            if isinstance(chunk, bytes):
                chunks.append(chunk)
        body = b"".join(chunks)
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            response.body_iterator = _single_body(body)
            return response
        masked = json.dumps(redact(payload, UserRole.guest, known)).encode()
        response.body_iterator = _single_body(masked)
        raw = [(key, value) for key, value in response.raw_headers if key.lower() != b"content-length"]
        raw.append((b"content-length", str(len(masked)).encode("latin-1")))
        response.raw_headers = raw
        return response
