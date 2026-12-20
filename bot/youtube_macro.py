#!/usr/bin/env python3
"""YouTube live chat macro via InnerTube (cookie + SAPISIDHASH auth).

YouTube blocked TV device-OAuth for live-chat send and for the public Data API
(403/400). Sending requires a logged-in browser Cookie header (works from
phone with Kiwi Browser DevTools — no desktop required).

Auto-best mode fetches the live 5-hour rotation from TNStats's API
({FYSC_API_BASE}/public/grind-rotation, auto-discovered from
tnstats.dev/pages/grind if FYSC_API_BASE is unset), falls back to the legacy
FNV-1a formula only if the API is unreachable (unless STRICT_API=1), maps the
winner via CHAT_COMMAND_MAP below (or CHAT_COMMAND_MAP_JSON env var),
and sends it with a "!" prefix.

Designed for GitHub Actions: configure via env vars or CLI flags.
Pass AUTO_BEST=1, leave COMMAND empty, or set COMMAND=auto / COMMAND=best
to automatically pick and send the best command for each 5-hour slot.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import ssl
import sys
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

ORIGIN = "https://www.youtube.com"
DEFAULT_API_KEY = "AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8"
DEFAULT_CLIENT_VERSION = "2.20260101.00.00"
USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Mobile Safari/537.36"
)

# --- TNStats 5-hour rotation predictor ---

GROWTH_ROTATE_MS = 5 * 3600 * 1000  # 5 hours

ROT_SPECIAL = {
    "christmas",
    "santa",
    "reindeer",
    "snowman",
    "gift",
    "elf",
    "cookies",
}

CONTENT_COMMANDS: list[tuple[str, str]] = [
    ("ad", "Ad"),
    ("album", "Album"),
    ("banger song", "Banger Song"),
    ("behind the scenes", "BTS"),
    ("broadcast", "Broadcast"),
    ("challenge video", "Challenge"),
    ("clip", "Clip"),
    ("community post", "Community Post"),
    ("compilation video", "Compilation"),
    ("cooking video", "Cooking"),
    ("documentary video", "Documentary"),
    ("flex", "Flex"),
    ("gaming video", "Gaming"),
    ("highlight video", "Highlight"),
    ("insane phonk song", "Insane Phonk"),
    ("live", "Live"),
    ("meme", "Meme"),
    ("moai sigma video", "Moai Sigma"),
    ("music video", "Music Video"),
    ("news video", "News"),
    ("podcast", "Podcast"),
    ("premiere video", "Premiere"),
    ("qna video", "Q&A"),
    ("review video", "Review"),
    ("short", "Short"),
    ("sponsor video", "Sponsor"),
    ("trending video", "Trending"),
    ("video", "Video"),
    ("viral", "Viral"),
    ("vlog", "Vlog"),
    ("christmas", "Christmas"),
    ("santa", "Santa"),
    ("reindeer", "Reindeer"),
    ("snowman", "Snowman"),
    ("gift", "Gift"),
    ("elf", "Elf"),
    ("cookies", "Cookies"),
]

# Edit these to match your live chat's exact "!" commands.
# Set a value to "" or None to skip/exclude that command from auto-selection.
# You can also override individual entries via the CHAT_COMMAND_MAP_JSON env var.
CHAT_COMMAND_MAP: dict[str, str] = {
    "ad": "!ad",
    "album": "!album",
    "banger song": "!bangersong",
    "behind the scenes": "!bts",
    "broadcast": "!broadcast",
    "challenge video": "!challenge",
    "clip": "!clip",
    "community post": "!communitypost",
    "compilation video": "!compilation",
    "cooking video": "!cooking",
    "documentary video": "!documentary",
    "flex": "!flex",
    "gaming video": "!gaming",
    "highlight video": "!highlight",
    "insane phonk song": "!insanephonk",
    "live": "!live",
    "meme": "!meme",
    "moai sigma video": "!moaisigma",
    "music video": "!musicvideo",
    "news video": "!news",
    "podcast": "!podcast",
    "premiere video": "!premiere",
    "qna video": "!qna",
    "review video": "!review",
    "short": "!short",
    "sponsor video": "!sponsor",
    "trending video": "!trending",
    "video": "!video",
    "viral": "!viral",
    "vlog": "!vlog",
    "christmas": "!christmas",
    "santa": "!santa",
    "reindeer": "!reindeer",
    "snowman": "!snowman",
    "gift": "!gift",
    "elf": "!elf",
    "cookies": "!cookies",
}

TIERS: list[tuple[int, str]] = [
    (449_000, "perfect"),
    (440_000, "godly"),
    (430_000, "insane"),
    (420_000, "great"),
    (410_000, "very good"),
    (400_000, "good"),
    (380_000, "decent"),
    (360_000, "bad"),
    (340_000, "very bad"),
    (320_000, "sucks"),
    (300_000, "catastrophic"),
    (275_000, "disaster"),
    (0, "hell"),
]

AUTO_COMMAND_KEYWORDS = {"auto", "best", "!auto", "!best"}


def _load_effective_command_map() -> dict[str, str]:
    merged = dict(CHAT_COMMAND_MAP)
    raw = os.getenv("CHAT_COMMAND_MAP_JSON", "").strip()
    if raw:
        try:
            overrides = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise BotError(f"Invalid CHAT_COMMAND_MAP_JSON: {exc}") from exc
        if not isinstance(overrides, dict):
            raise BotError("CHAT_COMMAND_MAP_JSON must be a JSON object")
        for k, v in overrides.items():
            merged[str(k).strip().lower()] = "" if v is None else str(v).strip()
    return merged


def get_rating(value: int) -> str:
    for threshold, label in TIERS:
        if value >= threshold:
            return label
    return "hell"


def growth_slot(now_ms: Optional[int] = None) -> int:
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    return now_ms // GROWTH_ROTATE_MS


def growth_hash(cmd_type: str, slot: int) -> int:
    """Exact 32-bit FNV-1a hash matching Math.imul(h, 16777619) >>> 0 in JS."""
    key = f"{cmd_type.lower()}|{slot}"
    h = 2166136261
    for ch in key:
        h ^= ord(ch)
        h = (h * 16777619) & 0xFFFFFFFF
    return h


DEFAULT_FYSC_API_BASE = "https://texas-apiprox-fyscs1-private44.tnstats.dev"
GRIND_PAGE_URL = "https://tnstats.dev/pages/grind"
_cached_api_base: Optional[str] = None
_cached_rotation: Optional[tuple[int, dict[str, Any], float]] = None


def discover_fysc_api_base(explicit_base: str = "") -> Optional[str]:
    """Return FYSC_API_BASE from arg/env, cache, or auto-discovery from tnstats.dev."""
    global _cached_api_base
    candidate = (explicit_base or os.getenv("FYSC_API_BASE", "")).strip().rstrip("/")
    if candidate:
        _cached_api_base = candidate
        return candidate
    if _cached_api_base:
        return _cached_api_base
    if DEFAULT_FYSC_API_BASE:
        _cached_api_base = DEFAULT_FYSC_API_BASE.rstrip("/")
        return _cached_api_base
    try:
        html = http_get_text(
            GRIND_PAGE_URL,
            headers={"User-Agent": USER_AGENT, "Cache-Control": "no-cache"},
        )
        m = re.search(
            r'window\.FYSC_API_BASE\s*=\s*["\'](https?://[^"\']+)["\']',
            html,
        ) or re.search(
            r'FYSC_API_BASE\s*[:=]\s*["\'](https?://[^"\']+)["\']',
            html,
        )
        if m:
            _cached_api_base = m.group(1).rstrip("/")
            return _cached_api_base
    except Exception:
        # If the default subdomain rotated, try auto-discovering the latest one from the page
        if not explicit_override:
            try:
                html = http_get_text(
                    GRIND_PAGE_URL,
                    headers={"User-Agent": USER_AGENT, "Cache-Control": "no-cache"},
                )
                m = re.search(
                    r'window\.FYSC_API_BASE\s*=\s*["\'](https?://[^"\']+)["\']',
                    html,
                ) or re.search(
                    r'FYSC_API_BASE\s*[:=]\s*["\'](https?://[^"\']+)["\']',
                    html,
                )
                if m and m.group(1).rstrip("/") != base:
                    new_base = m.group(1).rstrip("/")
                    raw2 = http_get_text(
                        f"{new_base}/public/grind-rotation",
                        headers={
                            "User-Agent": USER_AGENT,
                            "Accept": "application/json",
                            "Cache-Control": "no-cache",
                        },
                    )
                    data2 = json.loads(raw2)
                    if (
                        isinstance(data2, dict)
                        and isinstance(data2.get("h"), dict)
                        and isinstance(data2.get("slot"), int)
                    ):
                        _cached_api_base = new_base
                        _cached_rotation = (data2["slot"], data2["h"], now_mono)
                        return data2["slot"], data2["h"]
            except Exception:
                pass
        return None
    return None


def fetch_live_rotation(
    api_base: str = "",
    *,
    force: bool = False,
    now_ms: Optional[int] = None,
    retry_ttl_sec: float = 30.0,
) -> Optional[tuple[int, dict[str, Any]]]:
    """Fetch live {slot, h} from {FYSC_API_BASE}/public/grind-rotation with per-slot caching."""
    global _cached_rotation, _cached_api_base
    current_slot = growth_slot(now_ms)
    now_mono = time.monotonic()

    if not force and _cached_rotation is not None:
        cached_slot, cached_h, cached_at = _cached_rotation
        if cached_slot == current_slot:
            return cached_slot, cached_h
        # Avoid hammering if API hasn't rolled over yet
        if now_mono - cached_at < retry_ttl_sec:
            return cached_slot, cached_h

    explicit_override = bool((api_base or os.getenv("FYSC_API_BASE", "")).strip())
    base = discover_fysc_api_base(api_base)
    if not base:
        return None

    url = f"{base}/public/grind-rotation"
    try:
        raw = http_get_text(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
                "Cache-Control": "no-cache",
            },
        )
        data = json.loads(raw)
        if (
            isinstance(data, dict)
            and isinstance(data.get("h"), dict)
            and isinstance(data.get("slot"), int)
        ):
            _cached_rotation = (data["slot"], data["h"], now_mono)
            return data["slot"], data["h"]
    except Exception:
        return None
    return None


def rot_gain(
    cmd_type: str,
    slot: int,
    *,
    macro_mode: bool = False,
    rot_hashes: Optional[dict[str, Any]] = None,
) -> int:
    t = cmd_type.lower()
    if rot_hashes is not None:
        raw_h = rot_hashes.get(t, 500)
        try:
            h_val = int(raw_h)
        except (TypeError, ValueError):
            h_val = 500
    else:
        h_val = growth_hash(t, slot)
    frac = (h_val % 1001) / 1000.0
    lo = 150_000 if t in ROT_SPECIAL else 5_000
    hi = 450_000 if t in ROT_SPECIAL else 365_000
    raw = round((lo + (hi - lo) * frac) / 100.0) * 100
    return round(raw * (0.5 if macro_mode else 1.0))


def format_chat_command(
    cmd_type: str,
    cmd_map: Optional[dict[str, str]] = None,
) -> str:
    mapping = cmd_map if cmd_map is not None else CHAT_COMMAND_MAP
    mapped = (mapping.get(cmd_type) or "").strip()
    if not mapped:
        return ""
    return mapped if mapped.startswith("!") else f"!{mapped}"


def rank_commands(
    now_ms: Optional[int] = None,
    *,
    macro_mode: bool = False,
    cmd_map: Optional[dict[str, str]] = None,
    api_base: str = "",
    force_fetch: bool = False,
    strict_api: bool = False,
    rot_hashes: Optional[dict[str, Any]] = None,
    slot_override: Optional[int] = None,
) -> tuple[int, list[dict[str, Any]]]:
    source = "api"
    live_h = rot_hashes
    slot = slot_override if slot_override is not None else growth_slot(now_ms)

    if live_h is None:
        live = fetch_live_rotation(api_base, force=force_fetch, now_ms=now_ms)
        if live is not None:
            slot, live_h = live
            source = "api"
        elif strict_api:
            raise BotError(
                "Could not fetch live rotation from TNStats API "
                "(/public/grind-rotation). Set FYSC_API_BASE or disable STRICT_API."
            )
        else:
            source = "fallback-fnv1a"

    mapping = cmd_map if cmd_map is not None else _load_effective_command_map()
    ranked: list[dict[str, Any]] = []
    for cmd_type, label in CONTENT_COMMANDS:
        chat_cmd = format_chat_command(cmd_type, mapping)
        if not chat_cmd:
            continue
        value = rot_gain(cmd_type, slot, macro_mode=macro_mode, rot_hashes=live_h)
        ranked.append(
            {
                "type": cmd_type,
                "label": label,
                "chat_cmd": chat_cmd,
                "value": value,
                "rating": get_rating(value),
                "source": source,
            }
        )
    ranked.sort(key=lambda c: c["value"], reverse=True)
    return slot, ranked


def get_best_command(
    now_ms: Optional[int] = None,
    *,
    macro_mode: bool = False,
    cmd_map: Optional[dict[str, str]] = None,
    api_base: str = "",
    force_fetch: bool = False,
    strict_api: bool = False,
    rot_hashes: Optional[dict[str, Any]] = None,
    slot_override: Optional[int] = None,
) -> tuple[int, dict[str, Any]]:
    slot, ranked = rank_commands(
        now_ms,
        macro_mode=macro_mode,
        cmd_map=cmd_map,
        api_base=api_base,
        force_fetch=force_fetch,
        strict_api=strict_api,
        rot_hashes=rot_hashes,
        slot_override=slot_override,
    )
    if not ranked:
        raise BotError(
            "CHAT_COMMAND_MAP has no enabled commands. "
            "Map at least one command to a '!' prefix."
        )
    return slot, ranked[0]


def format_slot_time_left(now_ms: Optional[int] = None) -> str:
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    left_ms = GROWTH_ROTATE_MS - (now_ms % GROWTH_ROTATE_MS)
    left_min = max(0, (left_ms + 59_999) // 60_000)
    hrs, mins = divmod(left_min, 60)
    if hrs and mins:
        return f"{hrs}h {mins}m"
    if hrs:
        return f"{hrs}h"
    return f"{mins}m"


class BotError(RuntimeError):
    def __init__(self, message: str, *, status: int = 0, body: str = "") -> None:
        self.status = status
        self.body = body
        super().__init__(message)


# --- protobuf (InnerTube send_message params) ---


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while n > 0x7F:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n & 0x7F)
    return bytes(out)


def _tag(field: int, wire: int) -> bytes:
    return _encode_varint((field << 3) | wire)


def pb_ld(field: int, payload: bytes | str | list[bytes]) -> bytes:
    if isinstance(payload, list):
        payload = b"".join(payload)
    elif isinstance(payload, str):
        payload = payload.encode("utf-8")
    return _tag(field, 2) + _encode_varint(len(payload)) + payload


def pb_vt(field: int, value: int) -> bytes:
    return _tag(field, 0) + _encode_varint(value)


def b64_type_b2(payload: bytes) -> str:
    inner = base64.b64encode(payload).decode("ascii")
    uri = urllib.parse.quote(inner, safe="")
    return base64.b64encode(uri.encode("utf-8")).decode("ascii")


def send_message_params(channel_id: str, video_id: str) -> str:
    """YouTube.js LiveMessageParams shape."""
    cv_token = pb_ld(5, [pb_ld(1, channel_id), pb_ld(2, video_id)])
    raw = b"".join([pb_ld(1, cv_token), pb_vt(2, 1), pb_vt(3, 4)])
    return b64_type_b2(raw)


# --- cookies / SAPISIDHASH ---


def parse_cookie_header(cookie_header: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in cookie_header.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        cookies[name.strip()] = value.strip()
    return cookies


def pick_sapisid(cookies: dict[str, str]) -> str:
    for key in ("SAPISID", "__Secure-3PAPISID", "__Secure-1PAPISID"):
        if cookies.get(key):
            return cookies[key]
    raise BotError(
        "YOUTUBE_COOKIES is missing SAPISID / __Secure-3PAPISID. "
        "Copy the full Cookie header while logged into YouTube."
    )


def sapisidhash(sapisid: str, origin: str = ORIGIN) -> str:
    ts = int(time.time())
    digest = hashlib.sha1(f"{ts} {sapisid} {origin}".encode("utf-8")).hexdigest()
    return f"SAPISIDHASH {ts}_{digest}"


def cookie_auth_headers(cookie_header: str) -> dict[str, str]:
    cookies = parse_cookie_header(cookie_header)
    sapisid = pick_sapisid(cookies)
    return {
        "Cookie": cookie_header.strip(),
        "Authorization": sapisidhash(sapisid),
        "X-Origin": ORIGIN,
        "Origin": ORIGIN,
        "X-Goog-AuthUser": "0",
        "Referer": f"{ORIGIN}/",
    }


# --- HTTP ---


def http_request(
    method: str,
    url: str,
    *,
    headers: Optional[dict[str, str]] = None,
    body: Optional[bytes] = None,
    timeout: float = 30.0,
) -> tuple[int, str]:
    hdrs = {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    context = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise BotError(
            f"HTTP {exc.code} for {url}", status=exc.code, body=err_body
        ) from exc


def http_get_text(url: str, headers: Optional[dict[str, str]] = None) -> str:
    _, text = http_request("GET", url, headers=headers)
    return text


def http_get_final_url(url: str, headers: Optional[dict[str, str]] = None) -> str:
    class Capture(urllib.request.HTTPRedirectHandler):
        last = url

        def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
            Capture.last = urllib.parse.urljoin(req.full_url, newurl)
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    hdrs = {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs, method="GET")
    context = ssl.create_default_context()
    opener = urllib.request.build_opener(
        Capture(),
        urllib.request.HTTPSHandler(context=context),
    )
    try:
        with opener.open(req, timeout=30) as resp:
            Capture.last = resp.geturl()
            resp.read(1024)
    except urllib.error.HTTPError as exc:
        if getattr(exc, "url", None):
            return str(exc.url)
        raise BotError(f"HTTP {exc.code} for {url}", status=exc.code) from exc
    return Capture.last


def http_json(
    method: str,
    url: str,
    *,
    headers: Optional[dict[str, str]] = None,
    body: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    hdrs = {"Accept": "application/json"}
    data: Optional[bytes] = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    status, text = http_request(method, url, headers=hdrs, body=data)
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise BotError(f"Invalid JSON from {url}: {text[:200]}") from exc


# --- parsing ---


def extract_ytcfg(html: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for key in (
        "INNERTUBE_API_KEY",
        "INNERTUBE_CLIENT_VERSION",
        "DELEGATED_SESSION_ID",
        "VISITOR_DATA",
    ):
        match = re.search(rf'"{key}"\s*:\s*"([^"]+)"', html)
        if match:
            out[key] = match.group(1)
    if "VISITOR_DATA" not in out:
        match = re.search(r'"visitorData"\s*:\s*"([^"]+)"', html)
        if match:
            out["VISITOR_DATA"] = match.group(1)
    return out


def extract_json_assignment(html: str, var_name: str) -> Optional[dict[str, Any]]:
    for marker in (f"var {var_name} = ", f'window["{var_name}"] = '):
        idx = html.find(marker)
        if idx >= 0:
            idx += len(marker)
            try:
                payload, _ = json.JSONDecoder().raw_decode(html[idx:])
            except json.JSONDecodeError:
                return None
            return payload if isinstance(payload, dict) else None
    return None


def extract_video_id(value: str) -> Optional[str]:
    value = value.strip()
    if not value:
        return None
    if re.fullmatch(r"[\w-]{11}", value):
        return value
    patterns = [
        r"(?:youtube\.com/watch\?(?:[^#]*&)?v=|youtu\.be/|youtube\.com/live/|youtube\.com/embed/)([\w-]{11})",
        r"youtube\.com/shorts/([\w-]{11})",
    ]
    for pat in patterns:
        match = re.search(pat, value)
        if match:
            return match.group(1)
    return None


def extract_channel_handle(value: str) -> Optional[str]:
    value = value.strip()
    if not value:
        return None
    if value.startswith("@") and "/" not in value:
        return value[1:]
    match = re.search(r"youtube\.com/@([\w.-]+)", value)
    return match.group(1) if match else None


def extract_channel_id(value: str) -> Optional[str]:
    value = value.strip()
    if re.fullmatch(r"UC[\w-]{22}", value):
        return value
    match = re.search(r"youtube\.com/channel/(UC[\w-]{22})", value)
    return match.group(1) if match else None


def _find_live_video_in_html(html: str) -> Optional[str]:
    for match in re.finditer(
        r'"videoId":"([\w-]{11})"[^}]{0,400}?"style":"LIVE"', html
    ):
        return match.group(1)
    for match in re.finditer(
        r'"style":"LIVE"[^}]{0,400}?"videoId":"([\w-]{11})"', html
    ):
        return match.group(1)
    return None


def _channel_id_from_owner_renderer(obj: Any) -> Optional[str]:
    if not isinstance(obj, dict):
        return None
    owner = obj.get("videoOwnerRenderer")
    if not isinstance(owner, dict):
        return None
    cid = owner.get("channelId")
    if isinstance(cid, str) and cid.startswith("UC"):
        return cid
    nav = owner.get("navigationEndpoint")
    if isinstance(nav, dict):
        browse = (nav.get("browseEndpoint") or {}).get("browseId")
        if isinstance(browse, str) and browse.startswith("UC"):
            return browse
    return None


def _walk_find_video_owner_channel_id(obj: Any) -> Optional[str]:
    found = _channel_id_from_owner_renderer(obj)
    if found:
        return found
    if isinstance(obj, dict):
        for value in obj.values():
            found = _walk_find_video_owner_channel_id(value)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _walk_find_video_owner_channel_id(item)
            if found:
                return found
    return None


def extract_channel_id_from_watch_html(
    html: str, video_id: str = ""
) -> Optional[str]:
    player = extract_json_assignment(html, "ytInitialPlayerResponse")
    if player:
        details = player.get("videoDetails") or {}
        cid = details.get("channelId")
        if cid:
            return str(cid)
        micro = (player.get("microformat") or {}).get(
            "playerMicroformatRenderer"
        ) or {}
        cid = micro.get("externalChannelId")
        if cid:
            return str(cid)

    initial = extract_json_assignment(html, "ytInitialData")
    if initial:
        cid = _walk_find_video_owner_channel_id(initial)
        if cid:
            return cid

    owner_match = re.search(
        r'"videoOwnerRenderer"[\s\S]{0,2500}?"channelId"\s*:\s*"(UC[\w-]{22})"',
        html,
    )
    if owner_match:
        return owner_match.group(1)

    if video_id:
        near_video = re.search(
            rf'"videoId"\s*:\s*"{re.escape(video_id)}"[\s\S]{{0,5000}}?'
            r'"channelId"\s*:\s*"(UC[\w-]{22})"',
            html,
        )
        if near_video:
            return near_video.group(1)
    return None


def extract_live_chat_continuation(html: str) -> Optional[str]:
    """Pull the live chat reload continuation from the watch page."""
    initial = extract_json_assignment(html, "ytInitialData")
    if initial:
        blob = json.dumps(initial)
        match = re.search(
            r'"liveChatRenderer"[\s\S]{0,2000}?"reloadContinuationData"\s*:\s*\{\s*"continuation"\s*:\s*"([^"]+)"',
            blob,
        )
        if match:
            return match.group(1)
        match = re.search(
            r'"liveChatRenderer"[\s\S]{0,2000}?"continuation"\s*:\s*"([^"]+)"',
            blob,
        )
        if match:
            return match.group(1)

    match = re.search(
        r'"liveChatRenderer"[\s\S]{0,2000}?"continuation"\s*:\s*"([^"]+)"',
        html,
    )
    return match.group(1) if match else None


def parse_command_list(raw: str) -> list[str]:
    commands = [part.strip() for part in raw.split(",")]
    return [command for command in commands if command]


def is_auto_command_request(raw: str) -> bool:
    stripped = raw.strip().lower()
    return (not stripped) or (stripped in AUTO_COMMAND_KEYWORDS)


def gh_notice(title: str, message: str) -> None:
    safe_title = title.replace("\n", " ").replace("%", "%25").replace(":", "%3A")
    safe_msg = message.replace("%", "%25").replace("\r", "").replace("\n", "%0A")
    print(f"::notice title={safe_title}::{safe_msg}", flush=True)


def gh_error(message: str) -> None:
    safe = message.replace("%", "%25").replace("\r", "").replace("\n", "%0A")
    print(f"::error::{safe}", flush=True)


# --- InnerTube session ---


class YouTubeMacro:
    def __init__(self, cookie_header: str = "") -> None:
        self.cookie_header = cookie_header.strip()
        self.api_key = DEFAULT_API_KEY
        self.client_version = DEFAULT_CLIENT_VERSION
        self.visitor_data: Optional[str] = None
        self.delegated_session_id: Optional[str] = None
        self._bootstrapped = False

    def bootstrap(self) -> None:
        if self._bootstrapped:
            return
        headers = {"Cookie": self.cookie_header} if self.cookie_header else None
        html = http_get_text(f"{ORIGIN}/", headers=headers)
        cfg = extract_ytcfg(html)
        self.api_key = cfg.get("INNERTUBE_API_KEY", self.api_key)
        self.client_version = cfg.get(
            "INNERTUBE_CLIENT_VERSION", self.client_version
        )
        self.visitor_data = cfg.get("VISITOR_DATA")
        self.delegated_session_id = cfg.get("DELEGATED_SESSION_ID")
        self._bootstrapped = True

    def _headers(self, *, authed: bool) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "X-Youtube-Client-Name": "1",
            "X-Youtube-Client-Version": self.client_version,
            "Origin": ORIGIN,
            "Referer": f"{ORIGIN}/",
        }
        if authed:
            if not self.cookie_header:
                raise BotError("YOUTUBE_COOKIES is required to send chat")
            headers.update(cookie_auth_headers(self.cookie_header))
            if self.delegated_session_id:
                headers["X-Goog-PageId"] = self.delegated_session_id
        elif self.cookie_header:
            headers["Cookie"] = self.cookie_header
        return headers

    def innertube(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        authed: bool = False,
    ) -> dict[str, Any]:
        self.bootstrap()
        client: dict[str, Any] = {
            "clientName": "WEB",
            "clientVersion": self.client_version,
            "hl": "en",
            "gl": "US",
            "userAgent": USER_AGENT,
        }
        if self.visitor_data:
            client["visitorData"] = self.visitor_data
        body = {"context": {"client": client}, **payload}
        url = f"{ORIGIN}/youtubei/v1/{path}?prettyPrint=false&key={self.api_key}"
        status, text = http_request(
            "POST",
            url,
            headers=self._headers(authed=authed),
            body=json.dumps(body).encode("utf-8"),
        )
        try:
            data = json.loads(text) if text else {}
        except json.JSONDecodeError as exc:
            raise BotError(f"Invalid InnerTube JSON ({status}): {text[:200]}") from exc
        if isinstance(data, dict) and data.get("error"):
            raise BotError(
                f"InnerTube error on {path}",
                status=status,
                body=json.dumps(data)[:800],
            )
        return data

    def resolve_video_from_channel(self, channel: str) -> str:
        handle = extract_channel_handle(channel)
        channel_id = extract_channel_id(channel)
        headers = {"Cookie": self.cookie_header} if self.cookie_header else None
        if handle:
            final = http_get_final_url(f"{ORIGIN}/@{handle}/live", headers=headers)
            video_id = extract_video_id(final)
            if video_id:
                return video_id
            html = http_get_text(f"{ORIGIN}/@{handle}/streams", headers=headers)
            video_id = _find_live_video_in_html(html)
            if video_id:
                return video_id
            raise BotError(f"No active livestream for @{handle}")
        if channel_id:
            final = http_get_final_url(
                f"{ORIGIN}/channel/{channel_id}/live", headers=headers
            )
            video_id = extract_video_id(final)
            if video_id:
                return video_id
            raise BotError(f"No active livestream for {channel_id}")
        return self.resolve_video_from_channel("@" + channel.lstrip("@"))

    def resolve_channel_id(self, channel: str) -> Optional[str]:
        cid = extract_channel_id(channel)
        if cid:
            return cid
        handle = extract_channel_handle(channel) or channel.lstrip("@").strip()
        if not handle:
            return None
        data = self.innertube(
            "navigation/resolve_url",
            {"url": f"{ORIGIN}/@{handle.lstrip('@')}"},
            authed=False,
        )
        browse = (data.get("endpoint") or {}).get("browseEndpoint") or {}
        bid = browse.get("browseId")
        return str(bid) if bid else None

    def resolve_ids(self, video: str, channel: str) -> tuple[str, str, str]:
        video_id = extract_video_id(video) if video else None
        if not video_id and channel:
            video_id = self.resolve_video_from_channel(channel)
        if not video_id:
            raise BotError("Provide --video or --channel")

        headers = {"Cookie": self.cookie_header} if self.cookie_header else None
        html = http_get_text(f"{ORIGIN}/watch?v={video_id}", headers=headers)
        cfg = extract_ytcfg(html)
        if cfg.get("INNERTUBE_API_KEY"):
            self.api_key = cfg["INNERTUBE_API_KEY"]
        if cfg.get("INNERTUBE_CLIENT_VERSION"):
            self.client_version = cfg["INNERTUBE_CLIENT_VERSION"]
        if cfg.get("VISITOR_DATA"):
            self.visitor_data = cfg["VISITOR_DATA"]
        if cfg.get("DELEGATED_SESSION_ID"):
            self.delegated_session_id = cfg["DELEGATED_SESSION_ID"]
        self._bootstrapped = True

        channel_id = extract_channel_id_from_watch_html(html, video_id)
        if not channel_id and channel:
            channel_id = self.resolve_channel_id(channel)
        if not channel_id:
            try:
                oembed = http_json(
                    "GET",
                    "https://www.youtube.com/oembed?"
                    + urllib.parse.urlencode(
                        {
                            "url": f"{ORIGIN}/watch?v={video_id}",
                            "format": "json",
                        }
                    ),
                )
                handle = extract_channel_handle(str(oembed.get("author_url") or ""))
                if handle:
                    channel_id = self.resolve_channel_id("@" + handle)
            except BotError:
                pass
        if not channel_id:
            raise BotError(
                f"Could not resolve channelId for {video_id}. "
                "Pass channel=@handle as well."
            )
        return video_id, str(channel_id), html

    def send_message(self, channel_id: str, video_id: str, message: str) -> dict[str, Any]:
        message = message.replace("\r", " ").replace("\n", " ").strip()
        if not message:
            raise ValueError("empty message")
        if len(message) > 200:
            raise ValueError("message too long (>200)")

        payload = {
            "params": send_message_params(channel_id, video_id),
            "richMessage": {"textSegments": [{"text": message}]},
            "clientMessageId": str(uuid.uuid4()),
        }
        data = self.innertube("live_chat/send_message", payload, authed=True)
        if data.get("timeoutDurationUsec"):
            usec = int(data["timeoutDurationUsec"])
            raise BotError(f"Timed out from chat for ~{usec // 1_000_000}s")
        actions = data.get("actions") or []
        if not actions:
            raise BotError(
                "Send returned no actions. Cookies may be expired, chat may be "
                "closed, or the account cannot post in this chat.",
                body=json.dumps(data)[:800],
            )
        toast = json.dumps(actions)
        if "Error, try again" in toast and "liveChatTextMessageRenderer" not in toast:
            raise BotError(
                "Send rejected by YouTube. Refresh YOUTUBE_COOKIES and retry.",
                body=toast[:800],
            )
        if "RunAttestationCommand" in toast and "liveChatTextMessageRenderer" not in toast:
            print(
                "Warning: YouTube returned an attestation challenge; "
                "message may not have posted.",
                flush=True,
            )
        return data


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Send the best TNStats Web Grind command (or a fixed --command) "
            "to YouTube live chat using InnerTube + browser cookies."
        )
    )
    parser.add_argument("--video", default=os.getenv("YOUTUBE_VIDEO", ""))
    parser.add_argument("--channel", default=os.getenv("YOUTUBE_CHANNEL", ""))
    parser.add_argument(
        "--command",
        default=os.getenv("COMMAND", ""),
        help="Manual override command(s), comma-separated. Empty, 'auto', or 'best' enables auto-best.",
    )
    parser.add_argument(
        "--auto-best",
        action="store_true",
        default=os.getenv("AUTO_BEST", "").lower() in {"1", "true", "yes"},
        help="Auto-select the highest-value command each 5h slot.",
    )
    parser.add_argument(
        "--macro-mode",
        action="store_true",
        default=os.getenv("MACRO_MODE", "").lower() in {"1", "true", "yes"},
        help="Display Macro Mode (50%%) growth values when ranking commands.",
    )
    parser.add_argument(
        "--fysc-api-base",
        default=os.getenv("FYSC_API_BASE", ""),
        help="Optional override for TNStats FYSC_API_BASE (auto-discovered from tnstats.dev if blank).",
    )
    parser.add_argument(
        "--strict-api",
        action="store_true",
        default=os.getenv("STRICT_API", "").lower() in {"1", "true", "yes"},
        help="Fail instead of falling back to legacy FNV-1a when live rotation API is unreachable.",
    )
    parser.add_argument(
        "--interval-seconds",
        type=float,
        default=float(os.getenv("INTERVAL_SECONDS", "60")),
    )
    parser.add_argument(
        "--duration-minutes",
        type=float,
        default=float(os.getenv("DURATION_MINUTES", "30")),
    )
    parser.add_argument(
        "--count", type=int, default=int(os.getenv("SEND_COUNT", "0"))
    )
    parser.add_argument(
        "--cookies",
        default=os.getenv("YOUTUBE_COOKIES", ""),
        help="Logged-in YouTube Cookie header (required to send)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=os.getenv("DRY_RUN", "").lower() in {"1", "true", "yes"},
    )
    return parser.parse_args(argv)


def validate(args: argparse.Namespace) -> None:
    if not args.video and not args.channel:
        raise SystemExit("Provide --video and/or --channel")
    if args.interval_seconds < 1:
        raise SystemExit("interval-seconds must be >= 1")
    if args.duration_minutes <= 0 and args.count <= 0:
        raise SystemExit("Set a positive duration-minutes and/or count")
    if args.auto_best or is_auto_command_request(args.command):
        get_best_command(macro_mode=args.macro_mode, api_base=args.fysc_api_base, strict_api=args.strict_api)
    if not args.dry_run:
        if not args.cookies:
            gh_error(
                "Missing YOUTUBE_COOKIES. Phone OAuth can no longer send live "
                "chat (YouTube blocks it). Add the Cookie header from a logged-in "
                "YouTube session (Kiwi Browser on Android works)."
            )
            raise SystemExit("Missing --cookies / YOUTUBE_COOKIES")
        try:
            pick_sapisid(parse_cookie_header(args.cookies))
        except BotError as exc:
            gh_error(str(exc))
            raise SystemExit(str(exc)) from exc


def run(args: argparse.Namespace) -> int:
    validate(args)
    use_auto_best = args.auto_best or is_auto_command_request(args.command)
    manual_commands = [] if use_auto_best else parse_command_list(args.command)
    cmd_map = _load_effective_command_map() if use_auto_best else None
    interval = args.interval_seconds
    duration_sec = max(0.0, args.duration_minutes) * 60.0
    started_at = time.monotonic()
    end_at = started_at + duration_sec if duration_sec > 0 else None
    max_count = args.count if args.count > 0 else None
    retry_delay = max(5.0, min(interval, 30.0))

    print(
        f"video={args.video or '(auto)'} channel={args.channel or '(none)'} "
        f"interval={interval}s duration={args.duration_minutes}m "
        f"count={max_count or 'unlimited'} dry_run={args.dry_run} "
        f"auto_best={use_auto_best} macro_mode={args.macro_mode}",
        flush=True,
    )
    if not use_auto_best:
        if len(manual_commands) == 1:
            print(f"Manual command: {manual_commands[0]!r}", flush=True)
        else:
            print(
                f"Manual commands ({len(manual_commands)}): {manual_commands!r}",
                flush=True,
            )
    if end_at is not None:
        print(
            f"Will keep retrying API errors until {args.duration_minutes}m "
            "wall-clock is used up",
            flush=True,
        )

    bot = YouTubeMacro(cookie_header=args.cookies)
    video_id = extract_video_id(args.video) or "dry-run-video"
    channel_id = "dry-run-channel"
    resolved = False
    last_slot: Optional[int] = None

    def time_left() -> Optional[float]:
        if end_at is None:
            return None
        return end_at - time.monotonic()

    def duration_exhausted() -> bool:
        left = time_left()
        return left is not None and left <= 0

    def sleep_budget(seconds: float) -> bool:
        if duration_exhausted():
            return False
        left = time_left()
        wait = seconds if left is None else min(seconds, max(0.0, left))
        if wait > 0:
            time.sleep(wait)
        return not duration_exhausted()

    def pick_next_command(sent_idx: int) -> str:
        nonlocal last_slot
        if not use_auto_best:
            return manual_commands[sent_idx % len(manual_commands)]
        now_ms = int(time.time() * 1000)
        slot, best = get_best_command(
            now_ms,
            macro_mode=args.macro_mode,
            cmd_map=cmd_map,
            api_base=args.fysc_api_base,
            strict_api=args.strict_api,
        )
        if slot != last_slot:
            last_slot = slot
            src_tag = best.get("source", "api").upper()
            summary = (
                f"[Rotation slot {slot} | {src_tag}] Best: {best['label']} "
                f"(+{best['value']:,}) [{best['rating']}] -> {best['chat_cmd']} "
                f"(next change in {format_slot_time_left(now_ms)})"
            )
            print(summary, flush=True)
            if best.get("source") != "api":
                warn = (
                    "Could not reach TNStats live rotation API; using legacy FNV-1a "
                    "fallback which may be inaccurate."
                )
                print(f"Warning: {warn}", flush=True)
                if os.getenv("GITHUB_ACTIONS") == "true":
                    gh_notice("Rotation API Fallback", warn)
            if os.getenv("GITHUB_ACTIONS") == "true":
                gh_notice("Best Command", summary)
        return best["chat_cmd"]

    sent = 0
    errors = 0
    try:
        while True:
            if duration_exhausted():
                print("Duration reached; stopping", flush=True)
                break
            if max_count is not None and sent >= max_count:
                print("Send count reached; stopping", flush=True)
                break
            command = pick_next_command(sent)

            if args.dry_run:
                print(
                    f"[dry-run] would InnerTube send to {video_id}: {command}",
                    flush=True,
                )
                sent += 1
                if not sleep_budget(interval):
                    print("Duration reached; stopping", flush=True)
                    break
                continue

            try:
                if not resolved:
                    video_id, channel_id, _html = bot.resolve_ids(
                        args.video, args.channel
                    )
                    print(
                        f"Resolved video={video_id} channel={channel_id}",
                        flush=True,
                    )
                    cont = extract_live_chat_continuation(_html)
                    if cont:
                        print(
                            "Live chat continuation found on watch page",
                            flush=True,
                        )
                    else:
                        print(
                            "Warning: no live chat continuation on page — "
                            "stream may be offline",
                            flush=True,
                        )
                    resolved = True

                bot.send_message(channel_id, video_id, command)
                print(f"Sent #{sent + 1}: {command}", flush=True)
                sent += 1
                if max_count is not None and sent >= max_count:
                    print("Send count reached; stopping", flush=True)
                    break
                if not sleep_budget(interval):
                    print("Duration reached; stopping", flush=True)
                    break
            except BotError as exc:
                errors += 1
                left = time_left()
                left_txt = (
                    "unlimited"
                    if left is None
                    else f"{max(0.0, left):.0f}s left"
                )
                print(
                    f"API error #{errors} ({left_txt}): {exc}",
                    flush=True,
                )
                if exc.body:
                    print(exc.body[:500], flush=True)
                resolved = False
                if duration_exhausted():
                    print(
                        "Duration reached after API error; stopping",
                        flush=True,
                    )
                    break
                print(f"Retrying in {retry_delay}s...", flush=True)
                if not sleep_budget(retry_delay):
                    print(
                        "Duration reached during retry wait; stopping",
                        flush=True,
                    )
                    break
    except KeyboardInterrupt:
        print("Interrupted", flush=True)
        return 130

    elapsed = time.monotonic() - started_at
    print(
        f"Done. Total sends: {sent}, API errors: {errors}, "
        f"elapsed: {elapsed:.0f}s",
        flush=True,
    )
    if sent == 0 and max_count is not None and errors > 0 and end_at is None:
        return 1
    return 0


def main() -> None:
    args = parse_args()
    sys.exit(run(args))


if __name__ == "__main__":
    main()