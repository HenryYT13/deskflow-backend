from __future__ import annotations

import base64
import colorsys
import io
import json
import logging
import os
import re
import struct
import threading
import time
from typing import Any, Optional

import httpx
import spotipy
from spotipy.oauth2 import SpotifyOAuth

import config

logger = logging.getLogger("DeskFlow")
sp_client = None

DEFAULT_SPOTIFY_SCOPES = (
    "user-read-currently-playing "
    "user-read-playback-state "
    "user-modify-playback-state"
)

# Cache lưu trữ danh sách lời bài hát [(ms, text), ...]
cached_track_name = ""
cached_lyrics_timeline: list[tuple[int, str]] = []
_cover_color_cache: dict[str, str] = {}
_cover_rgb565_cache: dict[tuple[str, int], str] = {}
_bpm_cache: dict[str, Optional[float]] = {}
_history_file = os.path.join(os.path.dirname(__file__), "data", "spotify_history.json")
_history_lock = threading.Lock()
_last_recorded_key = ""
_AUDIO_FEATURES_CACHE: dict[str, dict] = {}
_audio_features_forbidden = False

# Biến lưu trạng thái nội suy tiến trình thời gian thực
_last_api_fetch_time = 0.0
_last_playback_data: Optional[dict[str, Any]] = None
_rate_limit_until = 0.0
_api_lock = threading.RLock()
_API_POLL_INTERVAL = 6.0  # Poll Spotify every 6s; interpolate progress/lyrics smoothly every 1s


class SpotifyControlError(Exception):
    """Structured error raised by Spotify control operations."""

    def __init__(
        self,
        code: str,
        message: str = "",
        status: int = 502,
        reason: Optional[str] = None,
        device: Optional[dict[str, Any]] = None,
        retry_after: Optional[int] = None,
    ):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status = status
        self.reason = reason
        self.device = device
        self.retry_after = retry_after

    def to_error_details(self) -> dict[str, Any]:
        details: dict[str, Any] = {"message": self.message}
        if self.reason:
            details["reason"] = self.reason
        if self.device:
            details["device"] = {
                "id": self.device.get("id"),
                "name": self.device.get("name"),
                "type": self.device.get("type"),
                "is_active": self.device.get("is_active"),
                "supports_volume": self.device.get("supports_volume"),
            }
        return details


def _resolve_cache_path() -> str:
    configured = getattr(config, "SPOTIFY_CACHE_PATH", "") or ""
    if configured:
        return configured
    cwd_cache = os.path.abspath(".spotify_cache")
    if os.path.exists(cwd_cache):
        return cwd_cache
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".spotify_cache"))


def _format_device(raw: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict) or not raw.get("id"):
        return None
    vol = raw.get("volume_percent")
    return {
        "id": str(raw.get("id")),
        "name": str(raw.get("name") or "Unknown Device"),
        "type": str(raw.get("type") or "Computer"),
        "is_active": bool(raw.get("is_active", False)),
        "is_restricted": bool(raw.get("is_restricted", False)),
        "supports_volume": bool(raw.get("supports_volume", True))
        if raw.get("supports_volume") is not None
        else True,
        "volume_percent": int(vol) if isinstance(vol, int) else None,
    }


def _record_listening_history(
    track: str,
    artist: str,
    album: str,
    cover_url: Optional[str],
    duration_ms: int,
) -> None:
    global _last_recorded_key
    key = f"{track}|{artist}"
    if not track or key == _last_recorded_key:
        return
    _last_recorded_key = key
    with _history_lock:
        try:
            os.makedirs(os.path.dirname(_history_file), exist_ok=True)
            rows = []
            if os.path.exists(_history_file):
                with open(_history_file, "r", encoding="utf-8") as f:
                    rows = json.load(f) or []
            rows.append({
                "track": track,
                "artist": artist,
                "album": album,
                "cover_url": cover_url,
                "duration_ms": duration_ms,
                "played_at": int(time.time()),
            })
            if len(rows) > 300:
                rows = rows[-300:]
            with open(_history_file, "w", encoding="utf-8") as f:
                json.dump(rows, f, ensure_ascii=False)
        except Exception as e:
            logger.debug(f"[Spotify History] Save skip: {e}")


def get_listening_stats() -> dict:
    with _history_lock:
        rows = []
        try:
            if os.path.exists(_history_file):
                with open(_history_file, "r", encoding="utf-8") as f:
                    rows = json.load(f) or []
        except Exception:
            rows = []

    track_counts: dict[str, dict] = {}
    artist_counts: dict[str, int] = {}
    hour_counts: dict[int, int] = {}
    days_set: set[str] = set()
    total_ms = 0
    for r in rows:
        t = str(r.get("track") or "")
        a = str(r.get("artist") or "Unknown")
        if not t:
            continue
        total_ms += int(r.get("duration_ms") or 180000)
        ts = int(r.get("played_at") or 0)
        if ts > 0:
            from datetime import datetime, timezone, timedelta
            dt_vn = datetime.fromtimestamp(ts, tz=timezone(timedelta(hours=7)))
            hour_counts[dt_vn.hour] = hour_counts.get(dt_vn.hour, 0) + 1
            days_set.add(dt_vn.strftime("%Y-%m-%d"))
        k = f"{t} — {a}"
        if k not in track_counts:
            track_counts[k] = {"track": t, "artist": a, "cover_url": r.get("cover_url"), "plays": 0}
        track_counts[k]["plays"] += 1
        for part in [p.strip() for p in a.split(",") if p.strip()]:
            artist_counts[part] = artist_counts.get(part, 0) + 1

    top_tracks = sorted(track_counts.values(), key=lambda x: x["plays"], reverse=True)[:10]
    top_artists = [
        {"artist": k, "plays": v}
        for k, v in sorted(artist_counts.items(), key=lambda kv: kv[1], reverse=True)[:5]
    ]
    peak_hr = max(hour_counts.items(), key=lambda kv: kv[1])[0] if hour_counts else None
    est_min = int(round(total_ms / 60000.0))
    return {
        "total_plays": len(rows),
        "estimated_minutes": est_min,
        "estimated_hours": round(est_min / 60.0, 1),
        "unique_tracks": len(track_counts),
        "active_days": len(days_set),
        "peak_hour": f"{peak_hr:02d}:00 - {(peak_hr + 1) % 24:02d}:00" if peak_hr is not None else "N/A",
        "top_tracks": top_tracks,
        "top_artists": top_artists,
        "recent": list(reversed(rows[-10:])),
    }


def _load_local_recent_history(limit: int = 20) -> list[dict[str, Any]]:
    with _history_lock:
        try:
            if not os.path.exists(_history_file):
                return []
            with open(_history_file, "r", encoding="utf-8") as f:
                rows = json.load(f) or []
        except Exception:
            return []
    items = []
    for r in reversed(rows[-max(1, min(50, limit)):]):
        items.append({
            "id": "",
            "name": r.get("track", "Unknown"),
            "artist": r.get("artist", "Unknown"),
            "album": r.get("album", ""),
            "cover_url": r.get("cover_url"),
            "played_at": str(r.get("played_at", "")),
            "source": "local_history",
        })
    return items


def _parse_retry_after(err: Exception) -> float:
    headers = getattr(err, "headers", None) or {}
    for k, v in headers.items():
        if str(k).lower() == "retry-after":
            try:
                return max(5.0, float(v))
            except (TypeError, ValueError):
                pass
    m = re.search(r"retry\s+(?:will\s+occur\s+)?after[:\s]+(\d+)", str(err), re.IGNORECASE)
    if m:
        return max(5.0, float(m.group(1)))
    return 60.0


def _classify_spotify_error(
    err: Exception,
    action: str,
    device: Optional[dict[str, Any]] = None,
) -> SpotifyControlError:
    global _rate_limit_until
    if isinstance(err, SpotifyControlError):
        return err

    http_status = getattr(err, "http_status", None)
    raw_reason = getattr(err, "reason", None)
    reason = str(raw_reason).strip() if raw_reason else ""
    msg_str = str(err)
    msg_lower = msg_str.lower()

    if http_status == 429 or "429" in msg_str:
        wait_sec = _parse_retry_after(err)
        _rate_limit_until = time.time() + wait_sec
        logger.warning(f"[Spotify Control] Rate-limited 429 on '{action}'; backing off {int(wait_sec)}s.")
        return SpotifyControlError(
            code="rate_limited",
            message=f"Spotify API rate-limited. Retry after {int(wait_sec)}s.",
            status=429,
            reason="RATE_LIMITED",
            device=device,
            retry_after=int(wait_sec),
        )

    if http_status == 401:
        logger.error(f"[Spotify Control] Authentication failure (401) during '{action}'.")
        return SpotifyControlError(
            code="spotify_auth_expired",
            message="Spotify OAuth token expired or revoked; re-authentication required.",
            status=503,
            reason=reason or "TOKEN_EXPIRED",
            device=device,
        )

    if http_status == 403:
        if "volume_control_disallow" in reason.lower() or "cannot control device volume" in msg_lower:
            dev_name = (device or {}).get("name") or "active device"
            return SpotifyControlError(
                code="volume_not_supported",
                message=f"Spotify device '{dev_name}' does not support remote volume control.",
                status=409,
                reason="VOLUME_CONTROL_DISALLOW",
                device=device,
            )
        if "premium_required" in reason.lower() or "premium required" in msg_lower:
            return SpotifyControlError(
                code="premium_required",
                message="Spotify Premium is required to control playback.",
                status=403,
                reason="PREMIUM_REQUIRED",
                device=device,
            )
        if "insufficient client scope" in msg_lower:
            return SpotifyControlError(
                code="insufficient_spotify_scope",
                message="Spotify OAuth token is missing required scope.",
                status=403,
                reason="INSUFFICIENT_SCOPE",
                device=device,
            )
        if "restricted" in reason.lower() or "restriction violated" in msg_lower:
            return SpotifyControlError(
                code="restricted_device",
                message=f"Spotify rejected '{action}' due to device/player restriction.",
                status=409,
                reason=reason or "RESTRICTION_VIOLATED",
                device=device,
            )
        return SpotifyControlError(
            code="spotify_forbidden",
            message=f"Spotify denied '{action}' (HTTP 403).",
            status=403,
            reason=reason or "FORBIDDEN",
            device=device,
        )

    if http_status == 404:
        return SpotifyControlError(
            code="no_active_device",
            message="No active Spotify Connect device available. Open Spotify on a device first.",
            status=409,
            reason=reason or "NO_ACTIVE_DEVICE",
            device=device,
        )

    return SpotifyControlError(
        code="spotify_api_error",
        message=f"Spotify '{action}' failed ({type(err).__name__}).",
        status=502,
        reason=reason or type(err).__name__,
        device=device,
    )


def get_playback_queue() -> dict:
    """Lấy danh sách bài hát tiếp theo trong hàng chờ Spotify."""
    global sp_client
    if not sp_client:
        return {"connected": False, "queue": []}
    with _api_lock:
        try:
            q = sp_client.queue() or {}
            items = []
            for it in (q.get("queue") or [])[:15]:
                imgs = (it.get("album") or {}).get("images") or []
                items.append({
                    "id": it.get("id", ""),
                    "name": it.get("name", "Unknown"),
                    "artist": ", ".join(a.get("name", "") for a in (it.get("artists") or [])),
                    "album": (it.get("album") or {}).get("name", ""),
                    "duration_ms": it.get("duration_ms", 0),
                    "cover_url": imgs[-1].get("url") if imgs else None,
                })
            curr = q.get("currently_playing")
            return {
                "connected": True,
                "current": (curr or {}).get("name") if isinstance(curr, dict) else None,
                "queue": items,
            }
        except Exception as e:
            logger.debug(f"[Spotify Queue] {type(e).__name__}: {getattr(e, 'http_status', '')}")
            return {"connected": bool(sp_client), "queue": [], "error": str(getattr(e, "reason", None) or type(e).__name__)}


def get_available_devices() -> list[dict[str, Any]]:
    """Liệt kê các thiết bị Spotify Connect khả dụng (kèm supports_volume và is_restricted)."""
    global sp_client
    if not sp_client:
        return []
    with _api_lock:
        try:
            res = sp_client.devices() or {}
            out: list[dict[str, Any]] = []
            for raw in (res.get("devices") or []):
                formatted = _format_device(raw)
                if formatted is not None:
                    out.append(formatted)
            return out
        except Exception as e:
            logger.warning(f"[Spotify Devices] Failed to list devices: {type(e).__name__} status={getattr(e, 'http_status', None)}")
            return []


def get_track_audio_features(track_id: str) -> dict:
    """Lấy BPM, Energy, Valence của bài hát đang phát (có cache; tự ngưng khi Spotify trả 403)."""
    global sp_client, _audio_features_forbidden
    if not track_id or _audio_features_forbidden:
        return {}
    if track_id in _AUDIO_FEATURES_CACHE:
        return _AUDIO_FEATURES_CACHE[track_id]
    if not sp_client:
        return {}
    with _api_lock:
        if _audio_features_forbidden:
            return {}
        try:
            feats = sp_client.audio_features([track_id]) or []
            f = feats[0] if feats and isinstance(feats[0], dict) else {}
            res = {
                "bpm": round(float(f.get("tempo", 0)), 1) if f.get("tempo") else None,
                "energy": round(float(f.get("energy", 0)), 2) if f.get("energy") is not None else None,
                "valence": round(float(f.get("valence", 0)), 2) if f.get("valence") is not None else None,
                "danceability": round(float(f.get("danceability", 0)), 2) if f.get("danceability") is not None else None,
            }
            _AUDIO_FEATURES_CACHE[track_id] = res
            if len(_AUDIO_FEATURES_CACHE) > 200:
                _AUDIO_FEATURES_CACHE.clear()
            return res
        except Exception as e:
            if getattr(e, "http_status", None) == 403:
                _audio_features_forbidden = True
                logger.info("[Spotify AudioFeatures] Endpoint returned 403 (deprecated/restricted); disabling further queries.")
            else:
                logger.debug(f"[Spotify AudioFeatures] {type(e).__name__}")
            return {}


def get_recently_played(limit: int = 20) -> list[dict[str, Any]]:
    """Lấy lịch sử bài hát vừa nghe gần nhất (fallback sang lịch sử cục bộ khi thiếu scope)."""
    global sp_client
    if not sp_client:
        return _load_local_recent_history(limit)
    with _api_lock:
        try:
            res = sp_client.current_user_recently_played(limit=min(50, max(1, limit))) or {}
            items = []
            for entry in (res.get("items") or []):
                tr = entry.get("track") or {}
                imgs = (tr.get("album") or {}).get("images") or []
                items.append({
                    "id": tr.get("id", ""),
                    "name": tr.get("name", "Unknown"),
                    "artist": ", ".join(a.get("name", "") for a in (tr.get("artists") or [])),
                    "album": (tr.get("album") or {}).get("name", ""),
                    "cover_url": imgs[-1].get("url") if imgs else None,
                    "played_at": entry.get("played_at", ""),
                })
            return items
        except Exception as e:
            if getattr(e, "http_status", None) == 403:
                logger.info("[Spotify History] Missing user-read-recently-played scope; serving local listening history.")
            else:
                logger.debug(f"[Spotify History] {type(e).__name__}")
            return _load_local_recent_history(limit)


def _fetch_track_bpm(track_id: Optional[str]) -> Optional[float]:
    global _audio_features_forbidden
    if not track_id or not sp_client or _audio_features_forbidden:
        return None
    if track_id in _bpm_cache:
        return _bpm_cache[track_id]
    bpm_val: Optional[float] = None
    try:
        feats = sp_client.audio_features([track_id])
        if feats and isinstance(feats, list) and feats[0] and feats[0].get("tempo"):
            bpm_val = round(float(feats[0]["tempo"]), 1)
    except Exception as e:
        if getattr(e, "http_status", None) == 403:
            _audio_features_forbidden = True
            logger.info("[Spotify] /audio-features returned 403; skipping BPM lookup for this session.")
        bpm_val = None
    if len(_bpm_cache) > 128:
        _bpm_cache.clear()
    _bpm_cache[track_id] = bpm_val
    return bpm_val


def extract_dominant_hex(cover_url: Optional[str]) -> Optional[str]:
    """Fetches album cover thumbnail and picks the most vibrant dominant color as #RRGGBB."""
    if not cover_url or not isinstance(cover_url, str):
        return None
    cached = _cover_color_cache.get(cover_url)
    if cached:
        return cached
    try:
        from PIL import Image
        with httpx.Client(timeout=4.0) as client:
            resp = client.get(cover_url)
            if resp.status_code != 200 or not resp.content:
                return None
        img = Image.open(io.BytesIO(resp.content)).convert("RGB").resize((24, 24))
        best_rgb = (255, 255, 255)
        best_score = -1.0
        sum_r = sum_g = sum_b = total = 0
        for r, g, b in img.getdata():
            sum_r += r
            sum_g += g
            sum_b += b
            total += 1
            _, s, v = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
            if v < 0.18 or v > 0.96:
                continue
            score = (s * 1.8) * (0.4 + v)
            if score > best_score:
                best_score = score
                best_rgb = (r, g, b)
        if best_score < 0.15 and total > 0:
            best_rgb = (sum_r // total, sum_g // total, sum_b // total)
        hex_col = f"#{best_rgb[0]:02X}{best_rgb[1]:02X}{best_rgb[2]:02X}"
        if len(_cover_color_cache) > 64:
            _cover_color_cache.clear()
        _cover_color_cache[cover_url] = hex_col
        return hex_col
    except Exception as e:
        logger.debug(f"[Spotify Ambient] Color extract skip: {e}")
        return None


def encode_image_bytes_to_rgb565_b64(raw_bytes: bytes, size: int = 48) -> Optional[str]:
    """Center-crops raw image bytes to a square, resizes to size x size, and packs little-endian RGB565 base64."""
    if not raw_bytes or size < 16 or size > 96:
        return None
    from PIL import Image
    img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
    w, h = img.size
    if w != h:
        side = min(w, h)
        left = (w - side) // 2
        top = (h - side) // 2
        img = img.crop((left, top, left + side, top + side))
    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
    img = img.resize((size, size), resample)
    buf = bytearray(size * size * 2)
    idx = 0
    for r, g, b in img.getdata():
        rgb565 = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
        struct.pack_into("<H", buf, idx, rgb565)
        idx += 2
    return base64.b64encode(bytes(buf)).decode("ascii")


def get_cover_rgb565_b64(cover_url: Optional[str], size: int = 48) -> Optional[str]:
    """Downloads album art thumbnail and returns cached little-endian RGB565 base64 for ESP32 vinyl view."""
    if not cover_url or not isinstance(cover_url, str):
        return None
    cache_key = (cover_url, int(size))
    cached = _cover_rgb565_cache.get(cache_key)
    if cached:
        return cached
    try:
        with httpx.Client(timeout=5.0) as client:
            resp = client.get(cover_url)
            if resp.status_code != 200 or not resp.content:
                return None
        b64 = encode_image_bytes_to_rgb565_b64(resp.content, size=int(size))
        if not b64:
            return None
        if len(_cover_rgb565_cache) > 32:
            _cover_rgb565_cache.clear()
        _cover_rgb565_cache[cache_key] = b64
        return b64
    except Exception as e:
        logger.debug(f"[Spotify Cover] RGB565 encode skip: {e}")
        return None


def init_spotify():
    global sp_client
    try:
        cache_path = _resolve_cache_path()
        scopes = getattr(config, "SPOTIFY_SCOPES", "") or DEFAULT_SPOTIFY_SCOPES
        sp_oauth = SpotifyOAuth(
            client_id=config.SPOTIFY_CLIENT_ID,
            client_secret=config.SPOTIFY_CLIENT_SECRET,
            redirect_uri=config.SPOTIFY_REDIRECT_URI,
            scope=scopes,
            open_browser=False,
            cache_path=cache_path,
        )
        # retries=0 avoids blocking worker threads; timeout=6 reduces sporadic 3s timeouts
        sp_client = spotipy.Spotify(auth_manager=sp_oauth, retries=0, requests_timeout=6)
        logger.info(
            "[Spotify] Khởi tạo Spotify Client API thành công (cache_exists=%s).",
            os.path.exists(cache_path),
        )
    except Exception as e:
        logger.error(f"[Spotify] Lỗi khởi tạo Spotify Client: {e}", exc_info=True)


def _require_client() -> Any:
    if not sp_client:
        raise SpotifyControlError(
            code="spotify_not_connected",
            message="Spotify client is not initialized on backend.",
            status=503,
            reason="NOT_INITIALIZED",
        )
    if time.time() < _rate_limit_until:
        wait = max(1, int(_rate_limit_until - time.time()))
        raise SpotifyControlError(
            code="rate_limited",
            message=f"Spotify API rate-limited. Retry after {wait}s.",
            status=429,
            reason="RATE_LIMITED",
            retry_after=wait,
        )
    return sp_client


def _resolve_target_device(
    preferred_device_id: Optional[str] = None,
    playback: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """Selects the best target Spotify Connect device.

    Priority:
    1. Explicit `preferred_device_id` (matched against live devices if available).
    2. Active unrestricted device from `sp_client.devices()`.
    3. Active device embedded in `playback["device"]`.
    4. First unrestricted available device.
    5. First available device (caller can inspect `is_restricted`).
    """
    client = sp_client
    if not client:
        return None

    devices: list[dict[str, Any]] = []
    try:
        res = client.devices() or {}
        for raw in (res.get("devices") or []):
            formatted = _format_device(raw)
            if formatted is not None:
                devices.append(formatted)
    except Exception as e:
        logger.warning(
            "[Spotify] Failed to query available devices (%s status=%s)",
            type(e).__name__,
            getattr(e, "http_status", None),
        )

    if preferred_device_id:
        pid = str(preferred_device_id).strip()
        for d in devices:
            if d["id"] == pid:
                return d
        return {
            "id": pid,
            "name": "Selected Device",
            "type": "Unknown",
            "is_active": False,
            "is_restricted": False,
            "supports_volume": True,
            "volume_percent": None,
        }

    for d in devices:
        if d["is_active"] and not d["is_restricted"]:
            return d

    if isinstance(playback, dict):
        pb_dev = _format_device(playback.get("device"))
        if pb_dev and not pb_dev["is_restricted"]:
            return pb_dev

    for d in devices:
        if not d["is_restricted"]:
            return d

    return devices[0] if devices else None


def _get_active_device_id() -> Optional[str]:
    dev = _resolve_target_device()
    return dev["id"] if dev else None


def _execute_device_command(
    action: str,
    invoke_fn,
    device_id: Optional[str] = None,
    playback: Optional[dict[str, Any]] = None,
    force_play_on_transfer: bool = True,
) -> dict[str, Any]:
    client = _require_client()
    target = _resolve_target_device(preferred_device_id=device_id, playback=playback)
    if not target:
        raise SpotifyControlError(
            code="no_active_device",
            message="No Spotify Connect device is currently available. Open Spotify on a device first.",
            status=409,
            reason="NO_ACTIVE_DEVICE",
        )
    if target.get("is_restricted"):
        raise SpotifyControlError(
            code="restricted_device",
            message=f"Spotify device '{target['name']}' is restricted and cannot be controlled remotely.",
            status=409,
            reason="RESTRICTED",
            device=target,
        )

    dev_id = target["id"]
    try:
        invoke_fn(client, dev_id)
        return target
    except Exception as first_err:
        status = getattr(first_err, "http_status", None)
        reason = str(getattr(first_err, "reason", "") or "")
        msg_lower = str(first_err).lower()

        # Idempotent handling when already playing / already paused
        if status == 403 and ("restriction violated" in msg_lower or "restricted" in reason.lower()):
            try:
                cur = client.current_playback() or {}
                if action == "play" and cur.get("is_playing") is True:
                    logger.info("[Spotify Control] 'play' already active on '%s' (idempotent).", target["name"])
                    return target
                if action == "pause" and cur.get("is_playing") is False:
                    logger.info("[Spotify Control] 'pause' already paused on '%s' (idempotent).", target["name"])
                    return target
            except Exception:
                pass

        # Recover when Spotify Connect device is listed but asleep/inactive (HTTP 404)
        if status == 404:
            logger.info(
                "[Spotify Control] '%s' returned 404 on device='%s'; activating via transfer_playback(force_play=%s).",
                action,
                target["name"],
                force_play_on_transfer,
            )
            try:
                client.transfer_playback(device_id=dev_id, force_play=force_play_on_transfer)
                if action != "play":
                    time.sleep(0.25)
                    invoke_fn(client, dev_id)
                return target
            except Exception as retry_err:
                raise _classify_spotify_error(retry_err, action=action, device=target) from retry_err

        raise _classify_spotify_error(first_err, action=action, device=target) from first_err


def start_playback(device_id: Optional[str] = None) -> dict[str, Any]:
    """Explicitly starts or resumes Spotify playback."""
    global _last_api_fetch_time
    with _api_lock:
        target = _execute_device_command(
            action="play",
            invoke_fn=lambda c, did: c.start_playback(device_id=did),
            device_id=device_id,
            force_play_on_transfer=True,
        )
        _last_api_fetch_time = 0.0
        if _last_playback_data is not None:
            _last_playback_data["is_playing"] = True
        logger.info("[Spotify Control] -> PLAY (device=%s)", target["name"])
        return {"success": True, "command": "play", "is_playing": True, "device": target}


def pause_playback(device_id: Optional[str] = None) -> dict[str, Any]:
    """Explicitly pauses Spotify playback.

    Always issues PUT /me/player/pause rather than trusting a potentially stale
    GET /me/player snapshot (Spotify Connect state is eventually consistent for
    ~300-500ms after a play command). Already-paused 403 responses are treated
    as idempotent success inside _execute_device_command.
    """
    global _last_api_fetch_time
    with _api_lock:
        target = _execute_device_command(
            action="pause",
            invoke_fn=lambda c, did: c.pause_playback(device_id=did),
            device_id=device_id,
            force_play_on_transfer=False,
        )
        _last_api_fetch_time = 0.0
        if _last_playback_data is not None:
            _last_playback_data["is_playing"] = False
        logger.info("[Spotify Control] -> PAUSE (device=%s)", target["name"])
        return {"success": True, "command": "pause", "is_playing": False, "device": target}


def play_pause_toggle(device_id: Optional[str] = None) -> dict[str, Any]:
    """Toggles Spotify playback state based on live playback status."""
    with _api_lock:
        client = _require_client()
        try:
            playback = client.current_playback()
        except Exception as e:
            raise _classify_spotify_error(e, action="toggle") from e

        if playback and playback.get("is_playing"):
            res = pause_playback(device_id=device_id)
            res["command"] = "pause"
            return res
        res = start_playback(device_id=device_id)
        res["command"] = "play"
        return res


def next_track(device_id: Optional[str] = None) -> dict[str, Any]:
    """Skips to the next Spotify track."""
    global _last_api_fetch_time
    with _api_lock:
        target = _execute_device_command(
            action="next",
            invoke_fn=lambda c, did: c.next_track(device_id=did),
            device_id=device_id,
            force_play_on_transfer=True,
        )
        _last_api_fetch_time = 0.0
        logger.info("[Spotify Control] -> NEXT (device=%s)", target["name"])
        return {"success": True, "command": "next", "device": target}


def previous_track(device_id: Optional[str] = None) -> dict[str, Any]:
    """Goes to the previous Spotify track."""
    global _last_api_fetch_time
    with _api_lock:
        target = _execute_device_command(
            action="previous",
            invoke_fn=lambda c, did: c.previous_track(device_id=did),
            device_id=device_id,
            force_play_on_transfer=True,
        )
        _last_api_fetch_time = 0.0
        logger.info("[Spotify Control] -> PREVIOUS (device=%s)", target["name"])
        return {"success": True, "command": "previous", "device": target}


def seek_track(position_ms: int, device_id: Optional[str] = None) -> dict[str, Any]:
    """Seeks playback to `position_ms` (milliseconds >= 0)."""
    global _last_api_fetch_time
    if isinstance(position_ms, bool):
        raise SpotifyControlError(
            code="invalid_position",
            message="position_ms must be a non-negative integer.",
            status=400,
        )
    try:
        pos = int(position_ms)
    except (TypeError, ValueError) as e:
        raise SpotifyControlError(
            code="invalid_position",
            message="position_ms must be a non-negative integer.",
            status=400,
        ) from e
    if pos < 0:
        raise SpotifyControlError(
            code="invalid_position",
            message="position_ms must be >= 0.",
            status=400,
        )

    with _api_lock:
        target = _execute_device_command(
            action="seek",
            invoke_fn=lambda c, did: c.seek_track(pos, device_id=did),
            device_id=device_id,
            force_play_on_transfer=True,
        )
        _last_api_fetch_time = 0.0
        if _last_playback_data is not None:
            dur = int(_last_playback_data.get("duration_ms") or 1)
            clamped = min(pos, dur) if dur > 1 else pos
            _last_playback_data["base_progress_ms"] = clamped
            _last_playback_data["progress_ms"] = clamped
            _last_playback_data["progress_pct"] = min(100, int((clamped / dur) * 100)) if dur > 0 else 0
        logger.info("[Spotify Control] -> SEEK %dms (device=%s)", pos, target["name"])
        return {"success": True, "command": "seek", "position_ms": pos, "device": target}


def transfer_playback_device(device_id: str, force_play: bool = True) -> dict[str, Any]:
    """Transfers Spotify Connect playback to `device_id`."""
    global _last_api_fetch_time
    dev_id = str(device_id or "").strip()
    if not dev_id:
        raise SpotifyControlError(code="device_id_required", message="device_id is required.", status=400)
    with _api_lock:
        client = _require_client()
        target = _resolve_target_device(preferred_device_id=dev_id)
        try:
            client.transfer_playback(device_id=dev_id, force_play=bool(force_play))
        except Exception as e:
            raise _classify_spotify_error(e, action="transfer", device=target) from e
        _last_api_fetch_time = 0.0
        logger.info("[Spotify Control] -> TRANSFER to %s (force_play=%s)", dev_id, bool(force_play))
        return {"success": True, "device_id": dev_id, "force_play": bool(force_play), "device": target}


def set_playback_volume(volume_percent: int, device_id: Optional[str] = None) -> dict[str, Any]:
    """Sets Spotify playback volume (0-100%) on the active or specified device."""
    global _last_api_fetch_time
    vol = max(0, min(100, int(volume_percent)))
    with _api_lock:
        client = _require_client()
        target = _resolve_target_device(preferred_device_id=device_id)
        if not target:
            raise SpotifyControlError(
                code="no_active_device",
                message="No Spotify Connect device available to adjust volume.",
                status=409,
                reason="NO_ACTIVE_DEVICE",
            )
        if target.get("is_restricted"):
            raise SpotifyControlError(
                code="restricted_device",
                message=f"Spotify device '{target['name']}' is restricted.",
                status=409,
                reason="RESTRICTED",
                device=target,
            )
        if target.get("supports_volume") is False:
            logger.warning(
                "[Spotify Control] Volume skipped: device='%s' (%s) reports supports_volume=False.",
                target["name"],
                target["type"],
            )
            raise SpotifyControlError(
                code="volume_not_supported",
                message=f"Spotify device '{target['name']}' ({target['type']}) does not allow remote volume control.",
                status=409,
                reason="VOLUME_CONTROL_DISALLOW",
                device=target,
            )

        dev_id = target["id"]
        try:
            client.volume(vol, device_id=dev_id)
        except Exception as first_err:
            status = getattr(first_err, "http_status", None)
            if status == 404:
                logger.info(
                    "[Spotify Control] volume() returned 404 on '%s'; activating device before retry.",
                    target["name"],
                )
                try:
                    client.transfer_playback(device_id=dev_id, force_play=False)
                    time.sleep(0.2)
                    client.volume(vol, device_id=dev_id)
                except Exception as retry_err:
                    raise _classify_spotify_error(retry_err, action="volume", device=target) from retry_err
            else:
                raise _classify_spotify_error(first_err, action="volume", device=target) from first_err

        real = get_current_volume()
        effective = vol if real is None else int(real)
        if _last_playback_data is not None:
            _last_playback_data["volume"] = effective
            _last_playback_data["volume_pct"] = effective
        _last_api_fetch_time = 0.0
        logger.info(
            "[Spotify Control] -> Set volume: %d%% (device=%s, readback=%s)",
            vol,
            target["name"],
            real,
        )
        return {
            "success": True,
            "requested": vol,
            "volume": effective,
            "applied": real is None or abs(effective - vol) <= 1,
            "device": target,
        }


def get_current_volume() -> Optional[int]:
    """Returns the active Spotify device volume (0-100), or None if unknown."""
    global sp_client
    if not sp_client:
        return None
    with _api_lock:
        try:
            playback = sp_client.current_playback()
            if playback and playback.get("device"):
                vol = playback["device"].get("volume_percent")
                if isinstance(vol, int):
                    return max(0, min(100, vol))
        except Exception as e:
            logger.warning(f"[Spotify] Could not read volume: {type(e).__name__}")
    cached_vol = (_last_playback_data or {}).get("volume")
    if isinstance(cached_vol, int):
        return cached_vol
    cached_legacy = (_last_playback_data or {}).get("volume_pct")
    return cached_legacy if isinstance(cached_legacy, int) else None


def get_diagnostics() -> dict[str, Any]:
    """Returns non-secret Spotify OAuth, device, and rate-limit diagnostics."""
    cache_path = _resolve_cache_path()
    cache_exists = os.path.exists(cache_path)
    cache_scopes = ""
    token_expired: Optional[bool] = None
    has_refresh_token = False
    if cache_exists:
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                tok = json.load(f) or {}
            cache_scopes = str(tok.get("scope") or "")
            has_refresh_token = bool(tok.get("refresh_token"))
            exp = tok.get("expires_at")
            if isinstance(exp, (int, float)):
                token_expired = exp < time.time()
        except Exception:
            pass

    devices = get_available_devices() if sp_client else []
    active_dev = next((d for d in devices if d.get("is_active")), None)
    now = time.time()
    return {
        "initialized": bool(sp_client),
        "cache_exists": cache_exists,
        "has_refresh_token": has_refresh_token,
        "token_expired": token_expired,
        "scopes": cache_scopes.split() if cache_scopes else [],
        "rate_limited_for_sec": max(0, int(_rate_limit_until - now)) if now < _rate_limit_until else 0,
        "audio_features_supported": not _audio_features_forbidden,
        "devices_count": len(devices),
        "active_device": active_dev,
    }


def parse_lrc(lrc_text: str):
    """Phân tích cú pháp chuỗi [mm:ss.xx] thành danh sách (mili_giay, text)"""
    timeline = []
    pattern = re.compile(r"\[(\d{2}):(\d{2})(?:\.(\d{2,3}))?\](.*)")
    for line in lrc_text.splitlines():
        match = pattern.match(line.strip())
        if match:
            mins = int(match.group(1))
            secs = int(match.group(2))
            ms_str = match.group(3) or "0"
            ms = int(ms_str) * 10 if len(ms_str) == 2 else int(ms_str)
            total_ms = (mins * 60 + secs) * 1000 + ms
            text = match.group(4).strip()
            if text:
                timeline.append((total_ms, text))
    timeline.sort(key=lambda x: x[0])
    return timeline


def fetch_live_lyrics(track_name: str, artist_name: str, duration_sec: int):
    """Lấy lời bài hát đồng bộ từ LrcLib API"""
    global cached_track_name, cached_lyrics_timeline
    if track_name == cached_track_name and cached_lyrics_timeline:
        return cached_lyrics_timeline

    cached_track_name = track_name
    cached_lyrics_timeline = []

    clean_track = re.sub(r"\(.*?\)|\[.*?\]", "", track_name).strip()
    clean_artist = artist_name.split(",")[0].strip()

    try:
        url = "https://lrclib.net/api/get"
        params = {
            "track_name": clean_track,
            "artist_name": clean_artist,
            "duration": duration_sec,
        }
        headers = {"User-Agent": "DeskFlow-Station/1.0 (https://github.com/HenryYT13)"}
        with httpx.Client(timeout=4.0) as client:
            res = client.get(url, params=params, headers=headers)
            if res.status_code == 200:
                data = res.json()
                synced = data.get("syncedLyrics")
                if synced:
                    cached_lyrics_timeline = parse_lrc(synced)
                    logger.info(f"[LrcLib] Đã tải lời đồng bộ cho bài: {clean_track} ({len(cached_lyrics_timeline)} dòng)")
                    return cached_lyrics_timeline
    except Exception as e:
        logger.warning(f"[LrcLib Warning] Không tìm thấy lời bài hát: {e}")

    return []


def _match_lyrics_window(progress_ms: int, timeline: list, window_size: int = 5):
    """
    Computes a 5-line synchronized lyric window around the current playback position.
    Returns: (curr_line, next_line, lyrics_window_list, active_index_in_window)
    """
    if not timeline:
        return ("♪ Đang phát nhạc ♪", "", ["", "", "♪ Đang phát nhạc ♪", "", ""], 2)

    curr_idx = -1
    for i, (ts, text) in enumerate(timeline):
        if progress_ms >= ts:
            curr_idx = i
        else:
            break

    if curr_idx == -1:
        curr_line = "..."
        next_line = timeline[0][1] if len(timeline) > 0 else ""
        first_lines = [item[1] for item in timeline[:4]]
        window = ["..."] + first_lines
        while len(window) < window_size:
            window.append("")
        return (curr_line, next_line, window[:window_size], 0)

    curr_line = timeline[curr_idx][1]
    next_line = timeline[curr_idx + 1][1] if curr_idx + 1 < len(timeline) else ""

    start_idx = max(0, curr_idx - 2)
    end_idx = min(len(timeline), start_idx + window_size)
    if end_idx - start_idx < window_size:
        start_idx = max(0, end_idx - window_size)

    window = [timeline[k][1] for k in range(start_idx, end_idx)]
    active_idx = curr_idx - start_idx

    while len(window) < window_size:
        window.append("")

    return (curr_line, next_line, window, active_idx)


def _match_lyrics(progress_ms: int, timeline: list):
    """Tìm câu hiện tại và câu kế tiếp dựa trên mốc mili-giây"""
    curr, nxt, _, _ = _match_lyrics_window(progress_ms, timeline, 5)
    return (curr, nxt)


def get_current_playing(force_api: bool = False):
    """
    Chỉ gọi Spotify API thực tế nếu đã cách lần trước >= 6.0 giây (và không bị 429).
    Trong các lần gọi trung gian, tự động bù giờ nội suy để trả về tiến trình và lời bài hát chuẩn xác.
    """
    global sp_client, _last_api_fetch_time, _last_playback_data, _rate_limit_until
    if not sp_client:
        return None

    now = time.time()

    # 0. Nếu đang trong thời gian chờ Retry-After của Spotify 429, không gọi API thêm
    if now < _rate_limit_until:
        return _last_playback_data

    # 1. Nếu chưa đủ _API_POLL_INTERVAL và đã có dữ liệu cache: Nội suy tiến trình theo đồng hồ máy tính
    if not force_api and _last_playback_data and (now - _last_api_fetch_time < _API_POLL_INTERVAL):
        if not _last_playback_data.get("is_playing"):
            paused = dict(_last_playback_data)
            vol = _last_playback_data.get("volume")
            if vol is None:
                vol = _last_playback_data.get("volume_pct")
            paused["volume"] = vol
            return paused

        elapsed_ms = int((now - _last_api_fetch_time) * 1000)
        dur_ms = _last_playback_data["duration_ms"]
        curr_prog_ms = min(dur_ms, _last_playback_data["base_progress_ms"] + elapsed_ms)
        curr_pct = min(100, int((curr_prog_ms / dur_ms) * 100)) if dur_ms > 0 else 0

        curr_l, next_l, window_l, active_idx = _match_lyrics_window(curr_prog_ms, cached_lyrics_timeline, 5)

        result = dict(_last_playback_data)
        result["progress_ms"] = curr_prog_ms
        result["progress_pct"] = curr_pct
        result["lyric_curr"] = curr_l
        result["lyric_next"] = next_l
        result["lyrics_window"] = window_l
        result["active_lyric_index"] = active_idx
        return result

    # 2. Đã đủ >= _API_POLL_INTERVAL: Gửi tối đa 1 request thực tế lên Spotify API
    with _api_lock:
        now = time.time()
        if now < _rate_limit_until:
            return _last_playback_data
        if not force_api and _last_playback_data and (now - _last_api_fetch_time < _API_POLL_INTERVAL):
            return _last_playback_data
        _last_api_fetch_time = now
        try:
            playback = sp_client.current_playback()

            if not playback or not playback.get("item"):
                dev = _format_device((playback or {}).get("device")) if isinstance(playback, dict) else None
                vol = dev.get("volume_percent") if dev else None
                _last_playback_data = {
                    "is_playing": False,
                    "track_id": None,
                    "track": "Tạm dừng / Chưa phát",
                    "artist": "N/A",
                    "base_progress_ms": 0,
                    "progress_ms": 0,
                    "duration_ms": 1,
                    "progress_pct": 0,
                    "lyric_curr": "",
                    "lyric_next": "",
                    "lyrics_window": ["", "", "", "", ""],
                    "active_lyric_index": 2,
                    "cover_url": None,
                    "volume": vol,
                    "device": dev,
                    "supports_volume": dev.get("supports_volume") if dev else None,
                }
                return _last_playback_data

            item = playback["item"]
            progress_ms = playback.get("progress_ms", 0) or 0
            duration_ms = item.get("duration_ms", 1) or 1
            progress_pct = int((progress_ms / duration_ms) * 100) if duration_ms > 0 else 0
            track_id = item.get("id")
            track_name = item.get("name", "Unknown Track")
            artist_name = ", ".join(a["name"] for a in item.get("artists", []))
            album_name = item.get("album", {}).get("name", "")
            duration_sec = int(duration_ms / 1000)
            dev = _format_device(playback.get("device"))
            vol = dev.get("volume_percent") if dev else (playback.get("device") or {}).get("volume_percent")

            # Lấy ảnh bìa Album & màu chủ đạo cho Ambient Light + BPM + History
            images = item.get("album", {}).get("images", [])
            cover_url = images[-1]["url"] if images else None
            display_cover_url = images[0]["url"] if images else cover_url
            ambient_hex = extract_dominant_hex(cover_url)
            bpm_val = _fetch_track_bpm(track_id)
            if playback.get("is_playing"):
                _record_listening_history(track_name, artist_name, album_name, display_cover_url, duration_ms)

            # Lấy lời bài hát từ cache hoặc API LrcLib
            timeline = fetch_live_lyrics(track_name, artist_name, duration_sec)
            curr_l, next_l, window_l, active_idx = _match_lyrics_window(progress_ms, timeline, 5)

            _last_playback_data = {
                "is_playing": bool(playback.get("is_playing", False)),
                "track_id": track_id,
                "track": track_name,
                "artist": artist_name,
                "album": album_name,
                "bpm": bpm_val,
                "base_progress_ms": progress_ms,
                "progress_ms": progress_ms,
                "duration_ms": duration_ms,
                "progress_pct": progress_pct,
                "lyric_curr": curr_l,
                "lyric_next": next_l,
                "lyrics_window": window_l,
                "active_lyric_index": active_idx,
                "cover_url": display_cover_url,
                "ambient_color": ambient_hex,
                "volume": vol,
                "device": dev,
                "supports_volume": dev.get("supports_volume") if dev else None,
                "shuffle_state": playback.get("shuffle_state"),
                "repeat_state": playback.get("repeat_state"),
            }
            return _last_playback_data

        except Exception as e:
            http_status = getattr(e, "http_status", None)
            if http_status == 429 or "429" in str(e):
                wait_sec = _parse_retry_after(e)
                _rate_limit_until = time.time() + wait_sec
                logger.warning(f"[Spotify] Bị rate-limit 429; tạm ngưng gọi Spotify API trong {int(wait_sec)}s.")
            else:
                logger.warning(f"[Spotify] Lỗi đọc bài đang phát: {e}")
            return _last_playback_data
