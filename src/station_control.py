"""
DeskFlow Station Control Module
Centralized manager for physical desk station controls:
- Display views & screen switching
- LED lighting, colors, dimming, onboard LED
- Clock style
- Sticky notes & exam countdown
- Groq AI quote generation
- Pomodoro timer
- Alarm scheduling & buzzer
- Remote settings management & system status telemetry
"""

import os
import json
import time
import uuid
import hashlib
import random
import re
import logging
import asyncio
import threading
import unicodedata
import httpx
from datetime import datetime, date, timedelta, timezone
from typing import Dict, Any, Optional, List, Tuple

import config
from alarm_engine import alarm_engine
import ota_variants
from ota_variants import FIRMWARE_VARIANTS, OtaCompatibilityError

logger = logging.getLogger("DeskFlow.StationControl")

VN_TZ = timezone(timedelta(hours=7))

SUPPORTED_CLOCK_STYLES = (
    "digital_classic",
    "digital_minimal",
    "digital_neon",
    "analog",
    "flip",
    "binary",
    "word"
)

STYLE_LEGACY_MAP = {
    "modern": "digital_classic",
    "minimal": "digital_minimal"
}

DEFAULT_CLOCK_CONFIG = {
    "style": "digital_classic",
    "time_format": "24h",
    "show_seconds": True,
    "show_date": True,
    "show_ampm": False,
    "language": "vi",
    "animation_enabled": True,
    "animation_speed": 1.0,
    "accent_color": "#38BDF8",
    "config_version": 1,
    "applied_by_station": False,
    "last_applied_style": "digital_classic",
    "last_error": None
}


def parse_strict_bool(val: Any, field_name: str) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        if val == 1:
            return True
        if val == 0:
            return False
        raise ValueError(f"{field_name} must be boolean or 0/1 (got {val})")
    if isinstance(val, str):
        v = val.strip().lower()
        if v in ("true", "1", "yes", "on"):
            return True
        if v in ("false", "0", "no", "off"):
            return False
        raise ValueError(f"{field_name} must be boolean (got '{val}')")
    raise ValueError(f"{field_name} must be boolean (got {type(val).__name__})")


def parse_strict_brightness(val: Any, clamp: bool = False) -> int:
    if isinstance(val, bool):
        raise ValueError("led_brightness cannot be boolean")
    try:
        b = int(val)
    except (TypeError, ValueError):
        raise ValueError(f"led_brightness must be an integer between 0 and 100 (got {val})")
    if clamp:
        return max(0, min(100, b))
    if b < 0 or b > 100:
        raise ValueError(f"led_brightness must be between 0 and 100 (got {b})")
    return b


def parse_strict_buzzer_duration(val: Any) -> int:
    if isinstance(val, bool):
        raise ValueError("buzzer_duration cannot be boolean")
    if val is None or val == "":
        raise ValueError("buzzer_duration cannot be empty")
    try:
        d = int(val)
    except (TypeError, ValueError):
        raise ValueError(f"buzzer_duration must be an integer between 10 and 1000 ms (got {val})")
    if d < 10 or d > 1000:
        raise ValueError(f"buzzer_duration must be between 10 and 1000 ms (got {d})")
    return d


def parse_strict_darkmode_mode(val: Any) -> str:
    if not isinstance(val, str):
        raise ValueError(f"darkmode_mode must be string (got {type(val).__name__})")
    v = val.strip().lower()
    if v in ("always", "always_on", "on", "dark"):
        return "always_on"
    if v in ("off", "light"):
        return "off"
    if v == "custom":
        return "custom"
    if v in ("scheduled", "sync", "auto"):
        return "scheduled"
    raise ValueError(f"darkmode_mode must be one of 'off', 'always_on', 'custom', 'scheduled', 'dark', 'light', 'sync' (got '{val}')")


def validate_time_str(val: Any, field_name: str) -> str:
    if not isinstance(val, str):
        raise ValueError(f"{field_name} must be a string in HH:mm format")
    s = val.strip()
    m = re.match(r"^(\d{1,2}):(\d{2})$", s)
    if not m:
        raise ValueError(f"Invalid time format for {field_name}: '{val}'. Must be HH:mm (00:00 - 23:59)")
    h, mn = int(m.group(1)), int(m.group(2))
    if h < 0 or h > 23 or mn < 0 or mn > 59:
        raise ValueError(f"Invalid hour/minute for {field_name}: '{val}'. Hour must be 0-23, minute 0-59")
    return f"{h:02d}:{mn:02d}"


def clean_ascii(text: str) -> str:
    if not text:
        return ""
    text = text.replace("đ", "d").replace("Đ", "D")
    nfd = unicodedata.normalize('NFD', text)
    return "".join(c for c in nfd if unicodedata.category(c) != 'Mn')


# ---------------------------------------------------------------------------
# Cached CPU sampler
# ---------------------------------------------------------------------------
# ``psutil.cpu_percent(interval=None)`` needs two calls spaced by at least one
# scheduler tick, and on small KVM guests even ``interval=0.1`` returns 0.0.
# A dedicated thread samples once per second so every caller gets a real,
# non-blocking value (this is what made Windows show "Server CPU 0.0%").
_cpu_sample_lock = threading.Lock()
_cpu_sample_value: float = 0.0
_cpu_last_known: float = 0.0
_cpu_sampler_started = False


def _cpu_sampler_loop() -> None:
    global _cpu_sample_value, _cpu_last_known
    try:
        import psutil
    except Exception:
        return
    psutil.cpu_percent(interval=None)
    time.sleep(0.5)
    while True:
        try:
            value = float(psutil.cpu_percent(interval=0.5))
        except Exception:
            value = 0.0
        value = max(0.0, min(100.0, value))
        with _cpu_sample_lock:
            _cpu_sample_value = value
            # On small KVM guests psutil sometimes samples an exact 0.0 even
            # while the CPU is busy. Keep the last useful reading for those.
            if value > 0.0:
                _cpu_last_known = value
        time.sleep(0.5)


def start_cpu_sampler() -> None:
    """Starts the background CPU sampler once per process."""
    global _cpu_sampler_started
    with _cpu_sample_lock:
        if _cpu_sampler_started:
            return
        _cpu_sampler_started = True
    thread = threading.Thread(target=_cpu_sampler_loop, name="cpu-sampler", daemon=True)
    thread.start()


def get_cpu_percent() -> float:
    """Returns the latest sampled CPU usage, falling back to a live sample."""
    start_cpu_sampler()
    with _cpu_sample_lock:
        cached = _cpu_sample_value
        last_known = _cpu_last_known
    if cached > 0.0:
        return cached
    try:
        import psutil
        # 0.3s is the smallest window that produced a non-zero value on the
        # production KVM guest; it is only used until the sampler warms up.
        live = max(0.0, min(100.0, float(psutil.cpu_percent(interval=0.3))))
    except Exception:
        live = 0.0
    if live > 0.0:
        with _cpu_sample_lock:
            globals()["_cpu_last_known"] = live
        return live
    return last_known


class StationControlManager:
    def __init__(self):
        self._config_lock = threading.RLock()
        self._mqtt_client = None
        self._mqtt_state: Dict[str, Any] = {
            "connected": False,
            "broker": getattr(config, "MQTT_BROKER", "localhost"),
            "port": getattr(config, "MQTT_PORT", 1883),
            "public_host": getattr(config, "MQTT_PUBLIC_HOST", "") or None,
            "public_port": getattr(config, "MQTT_PUBLIC_PORT", getattr(config, "MQTT_PORT", 1883)),
            "public_tls": bool(getattr(config, "MQTT_PUBLIC_TLS", getattr(config, "MQTT_PUBLIC_PORT", 1883) == 8883)),
            "tls": bool(getattr(config, "MQTT_TLS", False)),
            "auth_enabled": bool(getattr(config, "MQTT_USERNAME", "")),
            "connect_count": 0,
            "disconnect_count": 0,
            "last_connect_at": None,
            "last_disconnect_at": None,
            "last_disconnect_rc": None,
            "last_rx_at": None,
            "last_tx_at": None,
            "last_rx_topic": None,
            "last_tx_topic": None,
            "subscribed_topics": [],
        }
        self._groq_client = None
        self.device_status: Dict[str, Any] = {
            "battery_pct": 100,
            "voltage": 4.12,
            "wifi_rssi": -55,
            "spotify_track": "Chưa phát nhạc",
            "spotify_artist": "N/A",
            "weather": "28°C Nắng nhẹ",
            "math_active": False,
            "current_math_answer": None
        }
        self.device_settings: Dict[str, Any] = {
            "darkmode_mode": "off",
            "darkmode_start": "22:00",
            "darkmode_end": "06:00",
            "led_brightness": 100,
            "buzzer_enabled": True,
            "buzzer_duration": 40,
            "weather_alert_enabled": True,
            "weather_alert_time": "06:15",
            "weather_city": "Ha Long",
            "battery_low_thresh": 30,
            "battery_high_thresh": 80,
            "quote_schedules": ["06:30", "12:00", "20:00"],
            "clock_style": "digital_classic",
            "led_effect": "solid",
            "led_speed": 50,
            "led_rgb": False,
            "lamp_color": "#FFFFFF",
            "lamp_color2": "#000000",
            "led_gradient": False,
            "bpm_sync_enabled": False,
            "ambient_sync_enabled": False,
            "anti_oversleep_enabled": True,
            "anti_oversleep_delay_sec": 300,
            "ntfy_topic": "",
            "tkb_auto_sync_gcal": False,
            "boot_logo": {"title": "DESKFLOW", "sub": "STATION", "bitmap": ""},
            "active_mini_game": 0,
            "hardware_config_version": 1,
            "applied_by_station": False,
            "last_ack_error": None
        }
        self.clock_config: Dict[str, Any] = dict(DEFAULT_CLOCK_CONFIG)
        self.notes: List[Dict[str, Any]] = []
        self.active_note_id: Optional[str] = None
        self.countdowns: List[Dict[str, Any]] = []
        self.active_countdown_id: Optional[str] = None
        self.alarms: List[Dict[str, Any]] = []
        self.notifications: List[Dict[str, Any]] = []
        self._sse_queues: List[Any] = []
        self._ota_status: Dict[str, Any] = {
            "has_firmware": False,
            "version": None,
            "sha256": None,
            "size_bytes": 0,
            "uploaded_at": None,
            "last_flash_at": None,
            "station_progress": None,
        }
        self.selected_display_device_id: Optional[str] = None
        self._device_telemetry: Dict[str, Dict[str, Any]] = {}
        self._data_dir = os.path.join(os.path.dirname(__file__), "data")
        self._ota_dir = os.path.join(self._data_dir, "ota")
        self._settings_file = os.path.join(self._data_dir, "station_settings.json")
        self._melody_library_file = os.path.join(self._data_dir, "melody_library.json")
        self._melody_library: List[Dict[str, Any]] = self._load_melody_library()
        self._load_settings()
        self._load_ota_metadata()
        alarm_engine.set_anti_oversleep(
            enabled=self.device_settings.get("anti_oversleep_enabled", True),
            delay_sec=self.device_settings.get("anti_oversleep_delay_sec", 300),
        )
        alarm_engine.set_notify_hook(self.push_notification)
        self.laptop_status: Dict[str, Any] = {
            "cpu": 0.0,
            "ram": 0.0,
            "temp": 0.0,
            "battery": 0,
            "last_seen": 0
        }
        self.current_screen_mode: str = "main"
        self._last_spotify_cover: Optional[Dict[str, Any]] = None
        self._last_cover_push_ts: float = 0.0
        self._last_audio_ack: Optional[Dict[str, Any]] = None
        self._audio_ack_waiters: Dict[str, Dict[str, Any]] = {}
        self._last_audio_error: Optional[str] = None

    def _load_settings(self) -> None:
        try:
            if os.path.exists(self._settings_file):
                with open(self._settings_file, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                    if "device_settings" in saved and isinstance(saved["device_settings"], dict):
                        self.device_settings.update(saved["device_settings"])
                        try:
                            ver = int(self.device_settings.get("hardware_config_version", 1))
                            self.device_settings["hardware_config_version"] = max(1, ver)
                        except (ValueError, TypeError):
                            self.device_settings["hardware_config_version"] = 1
                    if "clock_config" in saved and isinstance(saved["clock_config"], dict):
                        self.clock_config.update(saved["clock_config"])
                    if "notes" in saved and isinstance(saved["notes"], list):
                        self.notes = saved["notes"]
                    if "active_note_id" in saved:
                        self.active_note_id = saved.get("active_note_id")
                    if "countdowns" in saved and isinstance(saved["countdowns"], list):
                        self.countdowns = saved["countdowns"]
                    if "active_countdown_id" in saved:
                        self.active_countdown_id = saved.get("active_countdown_id")
                    if "alarms" in saved and isinstance(saved["alarms"], list):
                        self.alarms = saved["alarms"]
                    if "selected_display_device_id" in saved:
                        self.selected_display_device_id = saved.get("selected_display_device_id")
        except Exception as e:
            logger.warning(f"[StationControl] Failed to load settings from file: {e}")

    def _save_settings(self) -> None:
        with self._config_lock:
            try:
                os.makedirs(self._data_dir, exist_ok=True)
                tmp_path = f"{self._settings_file}.{os.getpid()}.{threading.get_ident()}.tmp"
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump({
                        "device_settings": self.device_settings,
                        "clock_config": self.clock_config,
                        "notes": self.notes,
                        "active_note_id": self.active_note_id,
                        "countdowns": self.countdowns,
                        "active_countdown_id": self.active_countdown_id,
                        "alarms": self.alarms,
                        "selected_display_device_id": self.selected_display_device_id
                    }, f, indent=2, ensure_ascii=False)
                os.replace(tmp_path, self._settings_file)
            except Exception as e:
                logger.error(f"[StationControl] Failed to save settings to file: {e}")
                raise IOError(f"Failed to persist settings: {e}") from e

    def set_mqtt_client(self, client: Any) -> None:
        self._mqtt_client = client

    def record_mqtt_connect(self, subscribed_topics: Optional[List[str]] = None) -> None:
        with self._config_lock:
            self._mqtt_state["connected"] = True
            self._mqtt_state["connect_count"] = int(self._mqtt_state.get("connect_count", 0)) + 1
            self._mqtt_state["last_connect_at"] = int(time.time())
            if subscribed_topics is not None:
                self._mqtt_state["subscribed_topics"] = list(subscribed_topics)

    def record_mqtt_disconnect(self, rc: Any = None) -> None:
        with self._config_lock:
            self._mqtt_state["connected"] = False
            self._mqtt_state["disconnect_count"] = int(self._mqtt_state.get("disconnect_count", 0)) + 1
            self._mqtt_state["last_disconnect_at"] = int(time.time())
            self._mqtt_state["last_disconnect_rc"] = str(rc) if rc is not None else None

    def record_mqtt_rx(self, topic: str) -> None:
        with self._config_lock:
            self._mqtt_state["last_rx_at"] = int(time.time())
            self._mqtt_state["last_rx_topic"] = topic

    def record_mqtt_tx(self, topic: str) -> None:
        with self._config_lock:
            self._mqtt_state["last_tx_at"] = int(time.time())
            self._mqtt_state["last_tx_topic"] = topic

    def get_mqtt_status(self) -> Dict[str, Any]:
        with self._config_lock:
            state = dict(self._mqtt_state)
        client_connected = False
        if self._mqtt_client is not None and hasattr(self._mqtt_client, "is_connected"):
            try:
                client_connected = bool(self._mqtt_client.is_connected())
            except Exception:
                client_connected = False
        state["connected"] = bool(client_connected or state.get("connected"))
        last_station_seen = self.device_status.get("last_seen")
        state["station_last_seen"] = int(last_station_seen) if isinstance(last_station_seen, (int, float)) else None
        state["station_online"] = bool(
            isinstance(last_station_seen, (int, float)) and (time.time() - last_station_seen) < 90.0
        )
        return state

    def set_groq_client(self, client: Any) -> None:
        self._groq_client = client

    def bind_shared_state(
        self,
        device_status: Dict[str, Any],
        device_settings: Dict[str, Any],
        laptop_status: Dict[str, Any],
        groq_client: Optional[Any] = None
    ) -> None:
        self.device_status = device_status
        device_settings.update(self.device_settings)
        self.device_settings = device_settings
        self.laptop_status = laptop_status
        if groq_client:
            self._groq_client = groq_client

    def mqtt_publish(self, topic: str, payload_str: str, qos: int = 1, retain: bool = False) -> bool:
        if not self._mqtt_client:
            logger.warning(f"[StationControl] MQTT client not configured. Dropped publish to {topic}.")
            return False
        try:
            res = self._mqtt_client.publish(topic, payload_str, qos=qos, retain=retain)
            logger.info(f"[StationControl MQTT OUT] Topic: {topic} | Payload: {payload_str}")
            ok = getattr(res, "rc", 0) == 0
            if ok:
                self.record_mqtt_tx(topic)
            return ok
        except Exception as e:
            logger.error(f"[StationControl] MQTT publish error: {e}")
            return False

    def get_server_metrics(self) -> Dict[str, Any]:
        try:
            import psutil
            cpu_pct = get_cpu_percent()
            ram = psutil.virtual_memory()
            disk = psutil.disk_usage('/')
            disk_used_gb = round(disk.used / (1024 ** 3), 1)
            disk_total_gb = round(disk.total / (1024 ** 3), 1)
            uptime_seconds = int(time.time() - psutil.boot_time())
            uptime_hours = uptime_seconds // 3600
            uptime_mins = (uptime_seconds % 3600) // 60
            return {
                "cpu": max(0.0, min(100.0, round(cpu_pct, 1))),
                "ram_pct": max(0.0, min(100.0, round(ram.percent, 1))),
                "ram_used_mb": int(ram.used / (1024 * 1024)),
                "ram_total_mb": int(ram.total / (1024 * 1024)),
                "disk_used_gb": disk_used_gb,
                "disk_total_gb": disk_total_gb,
                "disk_pct": round(disk.percent, 1),
                "disk_str": f"{disk_used_gb} / {disk_total_gb}GB",
                "uptime": f"{uptime_hours}h {uptime_mins}m"
            }
        except Exception:
            return {
                "cpu": 0.0,
                "ram_pct": 0.0,
                "ram_used_mb": 0,
                "ram_total_mb": 0,
                "disk_used_gb": 0.0,
                "disk_total_gb": 20.0,
                "disk_pct": 0.0,
                "disk_str": "0.0 / 20.0GB",
                "uptime": "N/A"
            }

    STATION_ONLINE_TTL_SEC = 45.0

    def is_station_online(self, now: Optional[float] = None) -> bool:
        """True when the ESP32 station published a fresh heartbeat recently."""
        ts = time.time() if now is None else float(now)
        last_seen = float(self.device_status.get("last_seen", 0.0) or 0.0)
        if last_seen <= 0.0:
            return False
        return (ts - last_seen) <= self.STATION_ONLINE_TTL_SEC

    def on_audio_ack(self, data: Dict[str, Any]) -> None:
        """Records the latest hardware audio acknowledgement from deskflow/audio/ack."""
        to_notify: List[Tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
        with self._config_lock:
            cmd = str(data.get("command") or "")
            cmd_id = str(data.get("cmd_id") or "")
            ok = bool(data.get("ok", False))
            detail = str(data.get("detail") or "")
            ack_entry = {
                "cmd_id": cmd_id,
                "command": cmd,
                "ok": ok,
                "source": str(data.get("source") or "none"),
                "detail": detail,
                "external_speaker": bool(data.get("external_speaker", False)),
                "buzzer_enabled": bool(data.get("buzzer_enabled", True)),
                "audio_muted": bool(data.get("audio_muted", False)),
                "active_source": str(data.get("active_source") or "none"),
                "received_at": time.time(),
            }
            self._last_audio_ack = ack_entry
            self._last_audio_error = None if ok else (detail or "hardware_rejected")
            if "buzzer_enabled" in data:
                self.device_status["buzzer_enabled"] = bool(data.get("buzzer_enabled"))
            if "audio_muted" in data:
                self.device_status["audio_muted"] = bool(data.get("audio_muted"))
            if "external_speaker" in data:
                self.device_status["external_speaker"] = bool(data.get("external_speaker"))
            if "active_source" in data:
                self.device_status["audio_source"] = str(data.get("active_source") or "none")
            # Keep playback flags immediately coherent with confirmed hardware ACKs
            if ok:
                if cmd == "melody_play":
                    self.device_status["melody_playing"] = True
                    self.device_status["morse_playing"] = False
                elif cmd == "melody_stop":
                    self.device_status["melody_playing"] = False
                elif cmd == "morse_play":
                    self.device_status["morse_playing"] = True
                    self.device_status["melody_playing"] = False
                elif cmd == "morse_stop":
                    self.device_status["morse_playing"] = False
                elif cmd == "math_alarm_trigger":
                    self.device_status["alarm_active"] = True
                    self.device_status["melody_playing"] = False
                    self.device_status["morse_playing"] = False
                elif cmd == "stop_alarm":
                    self.device_status["alarm_active"] = False
                    self.device_status["melody_playing"] = False
                    self.device_status["morse_playing"] = False

            # Wake matching async ACK waiters (exact cmd_id first, or command name for legacy firmware)
            matched_keys: List[str] = []
            for key, waiter in list(self._audio_ack_waiters.items()):
                if (cmd_id and key == cmd_id) or (not cmd_id and waiter.get("command") == cmd):
                    waiter["ack"] = dict(ack_entry)
                    matched_keys.append(key)
                    to_notify.append((waiter["loop"], waiter["event"]))
            for k in matched_keys:
                self._audio_ack_waiters.pop(k, None)

        for loop, ev in to_notify:
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass

    def get_audio_status(self) -> Dict[str, Any]:
        """Returns consolidated station audio state and latest MQTT ack."""
        with self._config_lock:
            online = self.is_station_online()
            ext_spk = bool(self.device_status.get("external_speaker", False))
            buzzer_en = bool(
                self.device_status.get("buzzer_enabled", self.device_settings.get("buzzer_enabled", True))
            )
            muted = bool(self.device_status.get("audio_muted", False))
            mel_playing = bool(self.device_status.get("melody_playing", False))
            morse_playing = bool(self.device_status.get("morse_playing", False))
            alarm_active = bool(self.device_status.get("alarm_active", False))
            audio_src = str(self.device_status.get("audio_source") or "none")
            last_ack = dict(self._last_audio_ack) if self._last_audio_ack else None

            if not online:
                playback_state = "failed"
                last_error = "station_offline"
            elif mel_playing or morse_playing or alarm_active or audio_src not in ("", "none"):
                playback_state = "playing"
                last_error = None
            elif last_ack and not last_ack.get("ok") and (time.time() - float(last_ack.get("received_at", 0))) < 20.0:
                playback_state = "failed"
                last_error = str(last_ack.get("detail") or "hardware_rejected")
            else:
                playback_state = "stopped"
                last_error = self._last_audio_error if (last_ack and not last_ack.get("ok")) else None

            return {
                "success": True,
                "station_online": online,
                "buzzer_enabled": buzzer_en,
                "audio_muted": muted,
                "external_speaker": ext_spk,
                "audio_output_mode": "speaker_i2s" if ext_spk else "buzzer",
                "airplay": bool(self.device_status.get("airplay", False)),
                "audio_source": audio_src,
                "melody_playing": mel_playing,
                "morse_playing": morse_playing,
                "alarm_active": alarm_active,
                "playback_state": playback_state,
                "last_error": last_error,
                "last_audio_ack": last_ack,
            }

    def get_status(self) -> Dict[str, Any]:
        srv = self.get_server_metrics()
        now = time.time()

        sel_id = self.selected_display_device_id
        comp_metrics = None
        is_comp_online = False

        def _fresh(entry: Dict[str, Any]) -> bool:
            return bool(entry) and (now - entry.get("last_seen", 0)) < 15.0

        selected_entry = self._device_telemetry.get(sel_id) if sel_id else None
        if _fresh(selected_entry):
            comp_metrics = selected_entry
            is_comp_online = True
        else:
            # The selected machine is not reporting (app closed, never reported
            # in this run, etc.). Prefer whichever machine is still reporting so
            # a configuration applied from Windows is not shown as 0/0/0, and
            # move the selection to it. If nothing is live the values are zeroed
            # below instead of leaking the last stale reading (e.g. RAM 441).
            live_id, live_entry = None, None
            for dev_id, entry in self._device_telemetry.items():
                if _fresh(entry) and (live_entry is None or entry.get("last_seen", 0) > live_entry.get("last_seen", 0)):
                    live_id, live_entry = dev_id, entry
            if live_entry is not None:
                # Use a live machine's numbers for display, but DO NOT change the
                # user's explicit selection: rewriting it here is what made the
                # "spec device" choice revert to the most recent device.
                comp_metrics = live_entry
                is_comp_online = True
            elif (now - self.laptop_status.get("last_seen", 0)) < 60:
                # Legacy laptop_stats path (pre multi-device telemetry).
                comp_metrics = {
                    "cpu": self.laptop_status.get("cpu", 0),
                    "ram_pct": self.laptop_status.get("ram", 0),
                    "temp": self.laptop_status.get("temp", 0),
                    "battery": self.laptop_status.get("battery", 0),
                    "device_name": self.laptop_status.get("device_name", "Computer"),
                }
                is_comp_online = True

        comp_metrics = comp_metrics or {}
        comp_cpu = float(comp_metrics.get("cpu", 0))
        comp_ram = float(comp_metrics.get("ram_pct", comp_metrics.get("ram", 0)))
        comp_bat = int(comp_metrics.get("battery", 0))
        comp_name = str(comp_metrics.get("device_name", "Computer"))

        # Clamp to a displayable range. Keeping the last known values is better
        # than showing 0/0/0: the `online` flag already tells clients the machine
        # is gone, and clamping kills bogus readings such as RAM 441%.
        comp_cpu = max(0.0, min(100.0, comp_cpu))
        comp_ram = max(0.0, min(100.0, comp_ram))
        comp_bat = max(0, min(100, comp_bat))

        station_online = self.is_station_online(now)
        station_last_seen = float(self.device_status.get("last_seen", 0.0) or 0.0)
        real_bat_pct = int(self.device_status.get("battery_pct", 100))
        display_bat_pct = int(self.device_status.get("display_battery_pct", real_bat_pct))
        buzzer_on = bool(self.device_status.get("buzzer_enabled", self.device_settings.get("buzzer_enabled", True)))

        return {
            "esp_connected": station_online,
            "station": {
                "online": station_online,
                "connected": station_online,
                "last_seen": station_last_seen,
                "battery_pct": real_bat_pct,
                "display_battery_pct": display_bat_pct,
                "virtual_battery": bool(self.device_status.get("virtual_battery", False)),
                "voltage": float(self.device_status.get("voltage", 4.12)),
                "wifi_rssi": int(self.device_status.get("wifi_rssi", -55)),
                "fw_version": self.device_status.get("fw_version") or "2.0.3",
                "fw_variant": self.device_status.get("fw_variant"),
                "external_speaker": bool(self.device_status.get("external_speaker", False)),
                "airplay": bool(self.device_status.get("airplay", False)),
                "buzzer_enabled": buzzer_on,
                "audio_muted": bool(self.device_status.get("audio_muted", False)),
                "audio_source": str(self.device_status.get("audio_source") or "none"),
                "melody_playing": bool(self.device_status.get("melody_playing", False)),
                "morse_playing": bool(self.device_status.get("morse_playing", False)),
                "alarm_active": bool(self.device_status.get("alarm_active", False)),
                "last_audio_ack": dict(self._last_audio_ack) if self._last_audio_ack else None,
                "current_view": self.device_status.get("active_view") or self.current_screen_mode,
                "language": self.clock_config.get("language", "vi"),
                "weather": self.device_status.get("weather", "N/A"),
                "math_active": self.device_status.get("math_active", False)
            },
            "server": srv,
            "laptop": {
                "cpu": comp_cpu,
                "ram": comp_ram,
                "temp": comp_metrics.get("temp", 0),
                "battery": comp_bat,
                "device_name": comp_name,
                "online": is_comp_online
            },
            "computer": {
                "cpu": comp_cpu,
                "ram": comp_ram,
                "temp": comp_metrics.get("temp", 0),
                "battery": comp_bat,
                "device_name": comp_name,
                "online": is_comp_online
            }
        }

    def get_settings(self) -> Dict[str, Any]:
        return dict(self.device_settings)

    def update_settings(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        with self._config_lock:
            # Dark mode (supports off, always, always_on, custom, scheduled)
            darkmode_updated = False
            if "darkmode_mode" in updates:
                mode = parse_strict_darkmode_mode(updates["darkmode_mode"])
                self.device_settings["darkmode_mode"] = mode
                darkmode_updated = True

            if "darkmode_start" in updates:
                self.device_settings["darkmode_start"] = validate_time_str(updates["darkmode_start"], "darkmode_start")
                darkmode_updated = True

            if "darkmode_end" in updates:
                self.device_settings["darkmode_end"] = validate_time_str(updates["darkmode_end"], "darkmode_end")
                darkmode_updated = True

            # Hardware settings (LED Brightness & Buzzer)
            hw_updated = False
            if "led_brightness" in updates:
                b_val = parse_strict_brightness(updates["led_brightness"], clamp=True)
                self.device_settings["led_brightness"] = b_val
                hw_updated = True
            if "buzzer_enabled" in updates:
                bz_val = parse_strict_bool(updates["buzzer_enabled"], "buzzer_enabled")
                self.device_settings["buzzer_enabled"] = bz_val
                hw_updated = True
            if "buzzer_duration" in updates:
                d_val = parse_strict_buzzer_duration(updates["buzzer_duration"])
                self.device_settings["buzzer_duration"] = d_val
                hw_updated = True

            if hw_updated or darkmode_updated:
                self.device_settings["hardware_config_version"] = int(self.device_settings.get("hardware_config_version", 0)) + 1
                self.device_settings["applied_by_station"] = False
                self.device_settings["last_ack_error"] = None
                self._save_settings()
                self.publish_hardware_settings()

            if darkmode_updated:
                payload = {
                    "action": "config_darkmode",
                    "mode": self.device_settings.get("darkmode_mode", "off"),
                    "start": self.device_settings.get("darkmode_start", "22:00"),
                    "end": self.device_settings.get("darkmode_end", "06:00")
                }
                self.mqtt_publish("deskflow/display", json.dumps(payload))

            # Weather alert
            if "weather_alert_enabled" in updates:
                self.device_settings["weather_alert_enabled"] = bool(updates["weather_alert_enabled"])
            if "weather_alert_time" in updates:
                new_t = str(updates["weather_alert_time"]).strip()
                if re.match(r"^\d{1,2}:\d{2}$", new_t):
                    self.device_settings["weather_alert_time"] = new_t
                    try:
                        import scheduler
                        scheduler.reschedule_rain_check(new_t)
                    except Exception as e:
                        logger.warning(f"[StationControl] Could not reschedule rain check: {e}")
            if "weather_city" in updates:
                self.device_settings["weather_city"] = str(updates["weather_city"]).strip()

            # Battery thresholds
            if "battery_low_thresh" in updates:
                val = int(updates["battery_low_thresh"])
                if 5 <= val <= 50:
                    self.device_settings["battery_low_thresh"] = val
            if "battery_high_thresh" in updates:
                val = int(updates["battery_high_thresh"])
                if 60 <= val <= 100:
                    self.device_settings["battery_high_thresh"] = val

            # Quote schedules
            if "quote_schedules" in updates and isinstance(updates["quote_schedules"], list):
                valid_scheds = [s for s in updates["quote_schedules"] if isinstance(s, str) and ":" in s]
                valid_scheds.sort()
                self.device_settings["quote_schedules"] = valid_scheds

            # Clock style
            if "clock_style" in updates:
                style = updates["clock_style"]
                if style in ("modern", "flip", "minimal"):
                    self.device_settings["clock_style"] = style
                    self.mqtt_publish("deskflow/display", json.dumps({"action": "clock_style", "style": style}))

            # LED strip effects, RGB mode, Ambient sync, Anti-oversleep, Phone ntfy, AI TKB sync
            if "led_effect" in updates and isinstance(updates["led_effect"], str):
                self.device_settings["led_effect"] = updates["led_effect"].strip().lower()
            if "led_speed" in updates:
                self.device_settings["led_speed"] = max(5, min(100, int(updates["led_speed"])))
            if "led_rgb" in updates:
                self.device_settings["led_rgb"] = bool(updates["led_rgb"])
            if "ambient_sync_enabled" in updates:
                self.device_settings["ambient_sync_enabled"] = bool(updates["ambient_sync_enabled"])
            if "anti_oversleep_enabled" in updates:
                self.device_settings["anti_oversleep_enabled"] = bool(updates["anti_oversleep_enabled"])
                alarm_engine.set_anti_oversleep(enabled=self.device_settings["anti_oversleep_enabled"])
            if "anti_oversleep_delay_sec" in updates:
                sec = max(30, min(1800, int(updates["anti_oversleep_delay_sec"])))
                self.device_settings["anti_oversleep_delay_sec"] = sec
                alarm_engine.set_anti_oversleep(delay_sec=sec)
            if "ntfy_topic" in updates and isinstance(updates["ntfy_topic"], str):
                self.device_settings["ntfy_topic"] = updates["ntfy_topic"].strip()
            if "tkb_auto_sync_gcal" in updates:
                self.device_settings["tkb_auto_sync_gcal"] = bool(updates["tkb_auto_sync_gcal"])

            self._save_settings()
            return dict(self.device_settings)

    def is_darkmode_active(self, now_dt: Optional[datetime] = None) -> bool:
        mode = self.device_settings.get("darkmode_mode", "off")
        if mode in ("always", "always_on"):
            return True
        if mode == "off":
            return False
        if mode in ("scheduled", "custom"):
            if now_dt is None:
                try:
                    import zoneinfo
                    tz = zoneinfo.ZoneInfo("Asia/Ho_Chi_Minh")
                    now_dt = datetime.now(tz)
                except Exception:
                    now_dt = datetime.now()
            cur_min = now_dt.hour * 60 + now_dt.minute
            start_str = self.device_settings.get("darkmode_start", "22:00")
            end_str = self.device_settings.get("darkmode_end", "06:00")
            try:
                sh, sm = map(int, start_str.split(":"))
                eh, em = map(int, end_str.split(":"))
                start_min = sh * 60 + sm
                end_min = eh * 60 + em
            except Exception:
                return False

            if start_min == end_min:
                # Safe, predictable fallback: 0-duration interval is treated as inactive (Light mode)
                return False
            elif start_min < end_min:
                # Daytime span within single day (e.g. 06:30 to 18:30 or 20:00 to 23:00)
                return start_min <= cur_min < end_min
            else:
                # Overnight span crossing midnight (e.g. 22:00 to 06:00)
                return cur_min >= start_min or cur_min < end_min
        return False

    def get_station_snapshot(self) -> Dict[str, Any]:
        """Station hardware values reported by the ESP32 over MQTT."""
        with self._config_lock:
            snap: Dict[str, Any] = {
                "battery_pct": int(self.device_status.get("battery_pct", 0) or 0),
                "display_battery_pct": int(
                    self.device_status.get("display_battery_pct", self.device_status.get("battery_pct", 0)) or 0
                ),
                "virtual_battery": bool(self.device_status.get("virtual_battery", False)),
                "voltage": float(self.device_status.get("voltage", 0.0) or 0.0),
                "wifi_rssi": int(self.device_status.get("wifi_rssi", 0) or 0),
                "fw_version": self.device_status.get("fw_version") or "2.0.3",
                "current_view": self.device_status.get("active_view") or self.current_screen_mode,
                "station_online": self.is_station_online(),
                "last_seen": float(self.device_status.get("last_seen", 0.0) or 0.0),
                "buzzer_enabled": bool(
                    self.device_status.get("buzzer_enabled", self.device_settings.get("buzzer_enabled", True))
                ),
                "audio_muted": bool(self.device_status.get("audio_muted", False)),
                "audio_source": str(self.device_status.get("audio_source") or "none"),
            }
            for hw_key in (
                "mcu",
                "chip_id",
                "fw_variant",
                "external_speaker",
                "airplay",
                "sd_card",
                "flash_mb",
                "psram_mb",
                "ota_slot_bytes",
            ):
                if hw_key in self.device_status and self.device_status[hw_key] is not None:
                    snap[hw_key] = self.device_status[hw_key]
            return snap

    def sync_station_view(self, view: str) -> None:
        """Called when the ESP32 reports the screen it is actually showing."""
        view_clean = (view or "").strip().lower()
        if view_clean and view_clean != self.current_screen_mode:
            self.current_screen_mode = view_clean

    def switch_view(self, view: str, tkb_payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        view_clean = view.strip().lower()
        valid_views = (
            "main", "stats", "tkb", "weather", "lyrics", "clock",
            "notes", "countdown", "focus", "calendar", "game",
            "matrix", "vinyl", "github", "formulas",
            "analog", "lunar", "stopwatch", "donate",
        )
        if view_clean not in valid_views:
            raise ValueError(f"Invalid view '{view}'. Must be one of {valid_views}.")

        self.current_screen_mode = view_clean
        if view_clean == "main":
            self.mqtt_publish("deskflow/display", json.dumps({"action": "switch_view", "view": "main"}))
        elif view_clean == "stats":
            srv = self.get_server_metrics()
            # Reuse the same resolved computer metrics as /control/status. Reading
            # only the legacy laptop_status dict reported 0/0/0 for machines that
            # send metrics through the HTTP telemetry endpoint (Windows).
            comp = self.get_status().get("computer", {})
            payload = {
                "action": "switch_view",
                "view": "stats",
                "server": srv,
                "laptop": {
                    "cpu": comp.get("cpu", 0),
                    "ram_pct": comp.get("ram", 0),
                    "ram": comp.get("ram", 0),
                    "temp": comp.get("temp", 0),
                    "battery": comp.get("battery", 0),
                    "online": comp.get("online", False)
                }
            }
            self.mqtt_publish("deskflow/display", json.dumps(payload))
        elif view_clean == "weather":
            payload = {
                "action": "switch_view",
                "view": "weather",
                "city": clean_ascii(self.device_settings.get("weather_city", "Ha Long")),
                "weather": clean_ascii(self.device_status.get("weather", "28*C"))
            }
            self.mqtt_publish("deskflow/display", json.dumps(payload, ensure_ascii=False))
        elif view_clean == "lyrics":
            payload = {"action": "switch_view", "view": "lyrics", "curr": "Dang dong bo...", "next": ""}
            self.mqtt_publish("deskflow/display", json.dumps(payload, ensure_ascii=False))
        elif view_clean == "tkb":
            # Publish the schedule together with the view switch; a bare
            # switch_view left the station on a blank TKB screen.
            payload = None
            if tkb_payload:
                payload = dict(tkb_payload)
                payload["action"] = "switch_view"
                payload["view"] = "tkb"
            if payload:
                self.mqtt_publish("deskflow/display", json.dumps(payload, ensure_ascii=False))
            else:
                self.mqtt_publish("deskflow/display", json.dumps({"action": "switch_view", "view": "tkb"}))
        elif view_clean == "clock":
            self.mqtt_publish("deskflow/display", json.dumps({"action": "switch_view", "view": "clock"}))
        elif view_clean == "notes":
            self.sync_notes_to_station()
            self.mqtt_publish("deskflow/display", json.dumps({"action": "switch_view", "view": "notes"}))
        elif view_clean == "countdown":
            self.sync_countdowns_to_station()
            self.mqtt_publish("deskflow/display", json.dumps({"action": "switch_view", "view": "countdown"}))
        elif view_clean == "focus":
            self.mqtt_publish("deskflow/display", json.dumps({"action": "switch_view", "view": "focus"}))
        elif view_clean == "calendar":
            self.sync_calendar_to_station()
            self.mqtt_publish("deskflow/display", json.dumps({"action": "switch_view", "view": "calendar"}))
        elif view_clean in ("game", "matrix", "vinyl", "github", "formulas", "analog", "lunar", "stopwatch", "donate"):
            self.mqtt_publish("deskflow/display", json.dumps({"action": "switch_view", "view": view_clean}))
            if view_clean == "vinyl":
                self.republish_cached_spotify_cover(force=True)

        return {"success": True, "view": self.current_screen_mode}

    def publish_donation_stats(self, stats: Dict[str, Any]) -> None:
        """Broadcast ONLY anonymous global aggregate donation statistics."""
        if not self._mqtt_client:
            return
        stats_msg = {
            "completed_count": int(stats.get("completed_count") or 0),
            "completed_amount_vnd": int(stats.get("completed_amount_vnd") or 0),
        }
        self.mqtt_publish("deskflow/donation/stats", json.dumps(stats_msg, separators=(",", ":")), qos=1, retain=True)

    def publish_station_donation_session(self, station_id: str, session_payload: Dict[str, Any]) -> None:
        """Publish a unique station-scoped VietQR session privately to that ESP32 station."""
        if not self._mqtt_client or not station_id:
            return
        topic = f"deskflow/station/{station_id}/donation/session"
        self.mqtt_publish(
            topic,
            json.dumps(session_payload, ensure_ascii=False, separators=(",", ":")),
            qos=1,
            retain=True,
        )

    def publish_station_donation_confirmed(
        self,
        *,
        station_id: str,
        confirmation_id: str,
        amount_vnd: int,
        stats: Dict[str, Any],
        session_payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Publish a private verified donation confirmation ONLY to the originating ESP32 station."""
        if not self._mqtt_client or not station_id or int(amount_vnd) <= 0:
            return
        if session_payload is not None:
            self.publish_station_donation_session(station_id, session_payload)
        confirmed_msg = {
            "confirmation_id": confirmation_id,
            "amount_vnd": int(amount_vnd),
            "completed_count": int(stats.get("completed_count") or 0),
            "completed_amount_vnd": int(stats.get("completed_amount_vnd") or 0),
            "timestamp": int(time.time()),
        }
        self.mqtt_publish(
            f"deskflow/station/{station_id}/donation/confirmed",
            json.dumps(confirmed_msg, separators=(",", ":")),
            qos=1,
            retain=False,
        )

    def publish_donation_update(
        self,
        stats: Dict[str, Any],
        confirmed_amount_vnd: Optional[int] = None,
        config_payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Backward-compatible wrapper: publishes global stats only (never broadcasts private confirmations globally)."""
        self.publish_donation_stats(stats)

    def close_tkb(self) -> Dict[str, Any]:
        return self.switch_view("main")

    def set_station_language(self, language: str) -> Dict[str, Any]:
        """Switches the ESP32 UI language (menus + screens), not just the clock."""
        lang = "en" if str(language).strip().lower().startswith("en") else "vi"
        with self._config_lock:
            self.clock_config["language"] = lang
            self._save_settings()
        self.mqtt_publish(
            "deskflow/display",
            json.dumps({"action": "station_language", "language": lang}),
        )
        return {"success": True, "language": lang}

    @staticmethod
    def _normalize_hex_color(hex_color: str) -> str:
        """Normalizes #RRGGBB, RRGGBB, #RGB, 0xRRGGBB, #AARRGGBB, or named colors into #RRGGBB."""
        h = str(hex_color).strip()
        if h.startswith("0x") or h.startswith("0X"):
            h = "#" + h[2:]
        elif not h.startswith("#"):
            h = "#" + h

        clean = h[1:].strip()
        NAMED_COLORS = {
            "red": "FF0000", "green": "00FF00", "blue": "0000FF",
            "white": "FFFFFF", "yellow": "FFFF00", "cyan": "00FFFF",
            "magenta": "FF00FF", "pink": "FF69B4", "orange": "FFA500",
            "purple": "8B5CF6", "amber": "F59E0B", "emerald": "10B981",
            "warm": "FFC58F", "cool": "C8DCFF"
        }
        if clean.lower() in NAMED_COLORS:
            clean = NAMED_COLORS[clean.lower()]
        elif len(clean) == 3:
            clean = "".join(c * 2 for c in clean)
        elif len(clean) == 8:
            clean = clean[2:]  # Strip alpha channel from #AARRGGBB

        try:
            int(clean, 16)
            if len(clean) != 6:
                raise ValueError()
        except ValueError:
            raise ValueError(f"Invalid hex color '{hex_color}'. Use any #RRGGBB (e.g. #FF5500).")

        return f"#{clean.upper()}"

    def set_lamp_color(
        self,
        hex_color: str,
        hex_color2: Optional[str] = None,
        gradient: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Sets WS2812B LED lamp color (with optional #31 dual-color gradient)."""
        normalized = self._normalize_hex_color(hex_color)
        normalized2 = (
            self._normalize_hex_color(hex_color2)
            if hex_color2
            else str(self.device_settings.get("lamp_color2") or "#000000")
        )
        grad_val = (
            bool(gradient)
            if gradient is not None
            else bool(self.device_settings.get("led_gradient", False))
        )
        with self._config_lock:
            self.device_settings["lamp_color"] = normalized
            self.device_settings["lamp_color2"] = normalized2
            self.device_settings["led_gradient"] = grad_val
            self.device_settings["led_rgb"] = False
            self._save_settings()
        payload: Dict[str, Any] = {
            "action": "led_color",
            "hex": normalized,
            "hex2": normalized2,
            "gradient": grad_val,
        }
        msg = json.dumps(payload)
        self.mqtt_publish("deskflow/display", msg)
        self.mqtt_publish("deskflow/hardware", msg)
        return {
            "success": True,
            "hex": normalized,
            "hex2": normalized2,
            "gradient": grad_val,
        }

    def set_lamp_dim(self, led: Optional[Any] = None, screen: Optional[Any] = None) -> Dict[str, Any]:
        """Adjust the WS2812B LED ring brightness (0-100%).

        ``screen`` is accepted for backwards compatibility with older app builds
        but is ignored: the ST7789 backlight is wired to 3.3V and cannot be
        dimmed by software, so the OLED brightness control was removed from all
        clients and from the station firmware.
        """
        payload: Dict[str, Any] = {"action": "dim"}
        res: Dict[str, Any] = {"success": True}
        if led is not None:
            led_val = max(0, min(100, int(round(float(led)))))
            payload["led_bright"] = led_val
            payload["led_brightness"] = led_val
            res["led_bright"] = led_val
            with self._config_lock:
                self.device_settings["led_brightness"] = led_val
                # Debounce disk write by 1.0s so rapid slider dragging doesn't thrash flash/disk
                if getattr(self, "_settings_save_timer", None):
                    try:
                        self._settings_save_timer.cancel()
                    except Exception:
                        pass
                self._settings_save_timer = threading.Timer(1.0, self._save_settings)
                self._settings_save_timer.daemon = True
                self._settings_save_timer.start()
        msg = json.dumps(payload)
        self.mqtt_publish("deskflow/display", msg)
        self.mqtt_publish("deskflow/hardware", msg)
        return res

    def set_lamp_off(self) -> Dict[str, Any]:
        self.mqtt_publish("deskflow/display", json.dumps({"action": "led_off"}))
        return {"success": True, "lamp": "off"}

    def set_spotify_volume(self, volume: int) -> Dict[str, Any]:
        """Sets Spotify volume and mirrors it to the station OLED menu."""
        vol = max(0, min(100, int(round(float(volume)))))
        self.mqtt_publish("deskflow/display", json.dumps({"action": "spotify_volume", "volume": vol}))
        return {"success": True, "volume": vol}

    def publish_spotify_update(self, sp_data: Optional[Dict[str, Any]], qos: int = 0) -> bool:
        """Publishes current Spotify playback state to ESP32 and keeps device_status in sync."""
        if not isinstance(sp_data, dict):
            return False
        track = str(sp_data.get("track") or "Chưa phát nhạc")
        artist = str(sp_data.get("artist") or "N/A")
        is_playing = bool(sp_data.get("is_playing", False))
        self.device_status["spotify_track"] = track
        self.device_status["spotify_artist"] = artist
        payload = {
            "action": "spotify_update",
            "track": track,
            "artist": artist,
            "progress_pct": int(sp_data.get("progress_pct") or 0),
            "lyric_curr": str(sp_data.get("lyric_curr") or ""),
            "lyric_next": str(sp_data.get("lyric_next") or ""),
            "volume": sp_data.get("volume"),
            "is_playing": is_playing,
        }
        return self.mqtt_publish("deskflow/display", json.dumps(payload, ensure_ascii=False), qos=qos)

    def publish_spotify_ack(self, ack: Dict[str, Any], qos: int = 1) -> bool:
        """Publishes structured Spotify command execution acknowledgement over MQTT."""
        topic = getattr(config, "TOPIC_SPOTIFY_ACK", "deskflow/spotify/ack")
        payload = {
            "action": "spotify_command_ack",
            "ts": int(time.time()),
            **ack,
        }
        return self.mqtt_publish(topic, json.dumps(payload, ensure_ascii=False), qos=qos)

    def publish_spotify_cover(
        self,
        track: str,
        rgb565_b64: str,
        size: int = 48,
        cover_url: Optional[str] = None,
        qos: int = 0,
    ) -> bool:
        """Publishes 48x48 little-endian RGB565 album art to ESP32 vinyl view over deskflow/display."""
        if not rgb565_b64:
            return False
        payload = {
            "action": "spotify_cover",
            "w": int(size),
            "h": int(size),
            "track": str(track or ""),
            "rgb565_b64": rgb565_b64,
        }
        self._last_spotify_cover = {
            "payload": payload,
            "cover_url": cover_url,
            "track": str(track or ""),
        }
        self._last_cover_push_ts = time.time()
        if not self._mqtt_client:
            return False
        try:
            raw = json.dumps(payload, ensure_ascii=False)
            res = self._mqtt_client.publish("deskflow/display", raw, qos=qos)
            ok = getattr(res, "rc", 0) == 0
            if ok:
                self.record_mqtt_tx("deskflow/display")
                logger.info(
                    "[StationControl MQTT OUT] Topic: deskflow/display | action=spotify_cover track=%s size=%dx%d bytes=%d",
                    payload["track"], payload["w"], payload["h"], len(raw),
                )
            return ok
        except Exception as e:
            logger.error(f"[StationControl] MQTT cover publish error: {e}")
            return False

    def republish_cached_spotify_cover(self, force: bool = False) -> bool:
        """Re-sends the last album cover to a newly connected/switched ESP32 station."""
        cached = self._last_spotify_cover
        if not cached or not self._mqtt_client:
            return False
        now = time.time()
        if not force and (now - self._last_cover_push_ts) < 25.0:
            return False
        self._last_cover_push_ts = now
        try:
            raw = json.dumps(cached["payload"], ensure_ascii=False)
            res = self._mqtt_client.publish("deskflow/display", raw, qos=0)
            ok = getattr(res, "rc", 0) == 0
            if ok:
                self.record_mqtt_tx("deskflow/display")
                logger.info(
                    "[StationControl MQTT OUT] Topic: deskflow/display | action=spotify_cover (republish) track=%s",
                    cached["track"],
                )
            return ok
        except Exception as e:
            logger.error(f"[StationControl] MQTT cover republish error: {e}")
            return False

    def set_led(self, action: str) -> Dict[str, Any]:
        """Explicit on/off (plus legacy toggle/blink) for the WS2812B ring."""
        if action not in ("on", "off", "toggle", "blink"):
            raise ValueError("LED action must be 'on', 'off', 'toggle' or 'blink'.")
        self.mqtt_publish("deskflow/display", json.dumps({"action": "led", "act": action}))
        return {"success": True, "action": action}

    def get_clock_config(self) -> Dict[str, Any]:
        return dict(self.clock_config)

    def set_clock_config(self, updates: Dict[str, Any]) -> Dict[str, Any]:
        with self._config_lock:
            if not isinstance(updates, dict):
                raise ValueError("Payload must be a JSON object.")

        if "style" in updates:
            raw_style = str(updates["style"]).strip()
            num_to_style = {
                "1": "digital_classic",
                "2": "digital_minimal",
                "3": "digital_neon",
                "4": "analog",
                "5": "flip",
                "6": "binary",
                "7": "word"
            }
            if raw_style in num_to_style:
                raw_style = num_to_style[raw_style]
            style = STYLE_LEGACY_MAP.get(raw_style, raw_style)
            if style not in SUPPORTED_CLOCK_STYLES:
                raise ValueError(f"Invalid clock style '{raw_style}'. Must be one of {SUPPORTED_CLOCK_STYLES}.")
            self.clock_config["style"] = style
            self.device_settings["clock_style"] = style

        if "time_format" in updates:
            fmt = str(updates["time_format"]).strip().lower()
            if fmt not in ("12h", "24h"):
                raise ValueError("time_format must be '12h' or '24h'.")
            self.clock_config["time_format"] = fmt

        if "show_seconds" in updates:
            self.clock_config["show_seconds"] = bool(updates["show_seconds"])

        if "show_date" in updates:
            self.clock_config["show_date"] = bool(updates["show_date"])

        if "show_ampm" in updates:
            self.clock_config["show_ampm"] = bool(updates["show_ampm"])

        if "language" in updates:
            lang = str(updates["language"]).strip().lower()
            if lang not in ("vi", "en"):
                raise ValueError("language must be 'vi' or 'en'.")
            self.clock_config["language"] = lang

        if "animation_enabled" in updates:
            self.clock_config["animation_enabled"] = bool(updates["animation_enabled"])

        if "animation_speed" in updates:
            try:
                spd = float(updates["animation_speed"])
                if 0.5 <= spd <= 2.0:
                    self.clock_config["animation_speed"] = round(spd, 2)
            except (ValueError, TypeError):
                pass

        if "accent_color" in updates:
            col = str(updates["accent_color"]).strip()
            if re.match(r"^#[0-9a-fA-F]{6}$", col):
                self.clock_config["accent_color"] = col.upper()

        self.clock_config["config_version"] = int(self.clock_config.get("config_version", 1)) + 1
        self.clock_config["applied_by_station"] = False
        self.clock_config["last_error"] = None

        self._save_settings()
        self.publish_clock_config()

        return dict(self.clock_config)

    def publish_clock_config(self) -> None:
        payload = {
            "action": "clock_style",
            "config_version": self.clock_config["config_version"],
            "style": self.clock_config["style"],
            "time_format": self.clock_config["time_format"],
            "show_seconds": self.clock_config["show_seconds"],
            "show_date": self.clock_config["show_date"],
            "show_ampm": self.clock_config["show_ampm"],
            "language": self.clock_config["language"],
            "animation_enabled": self.clock_config["animation_enabled"],
            "animation_speed": self.clock_config["animation_speed"],
            "accent_color": self.clock_config["accent_color"]
        }
        msg = json.dumps(payload, ensure_ascii=False)
        self.mqtt_publish("deskflow/clock_style", msg)
        self.mqtt_publish("deskflow/display", msg)

    def on_clock_style_ack(self, payload: Dict[str, Any]) -> bool:
        ver = payload.get("config_version")
        status = payload.get("status")
        err = payload.get("error")
        style = payload.get("style")

        logger.info(f"[StationControl] Clock Style ACK received: version={ver}, status={status}, style={style}")

        if ver == self.clock_config.get("config_version"):
            self.clock_config["applied_by_station"] = (status == "applied")
            self.clock_config["last_applied_style"] = style or self.clock_config["style"]
            self.clock_config["last_error"] = err
            self._save_settings()
            return True
        else:
            logger.warning(f"[StationControl] Ignored stale/mismatched ACK (got v{ver}, current is v{self.clock_config.get('config_version')})")
            return False

    def on_clock_style_request(self, payload: Dict[str, Any]) -> None:
        logger.info(f"[StationControl] Station requested latest clock config: {payload}")
        self.publish_clock_config()

    def on_station_language_update(self, data: Dict[str, Any]) -> None:
        lang = str(data.get("language", "")).strip().lower()
        if lang not in ("vi", "en"):
            return
        with self._config_lock:
            if self.clock_config.get("language") != lang:
                self.clock_config["language"] = lang
                self.clock_config["config_version"] = int(self.clock_config.get("config_version", 1)) + 1
                self.clock_config["applied_by_station"] = True
                self._save_settings()
                self.publish_clock_config()
                logger.info(f"[StationControl] Station language synced from ESP32 -> '{lang}' (v{self.clock_config['config_version']})")

    def set_clock_style(self, style: str) -> Dict[str, Any]:
        return self.set_clock_config({"style": style})

    # --- Persistent Notes CRUD & Station Pinning ---
    def sync_notes_to_station(self) -> bool:
        notes_list = []
        for n in self.notes[:10]:
            notes_list.append({
                "id": n.get("id", ""),
                "title": n.get("title", ""),
                "content": n.get("content", ""),
                "is_pinned": (n.get("id") == self.active_note_id)
            })
        payload = {"action": "sync_notes", "notes": notes_list}
        return self.mqtt_publish("deskflow/display", json.dumps(payload, ensure_ascii=False))

    def sync_countdowns_to_station(self) -> bool:
        cd_items = self.get_countdowns()
        cd_list = []
        for c in cd_items[:10]:
            cd_list.append({
                "id": c.get("id", ""),
                "title": c.get("title", ""),
                "target_date": c.get("target_date", ""),
                "days_left": c.get("days_left", 0),
                "is_expired": c.get("is_expired", False),
                "is_pinned": c.get("is_active_on_station", False)
            })
        payload = {"action": "sync_countdowns", "countdowns": cd_list}
        return self.mqtt_publish("deskflow/display", json.dumps(payload, ensure_ascii=False))

    def sync_calendar_to_station(self) -> bool:
        try:
            from calendar_service import calendar_service
            return calendar_service.push_to_station()
        except Exception as e:
            logger.warning(f"[StationControl] Failed to sync calendar to station: {e}")
            return False

    def publish_hardware_settings(self, force: bool = False) -> bool:
        hw_payload = {
            "action": "hardware_settings",
            "hardware_config_version": self.device_settings.get("hardware_config_version", 1),
            "force_sync": force,
            "led_brightness": self.device_settings.get("led_brightness", 100),
            "buzzer_enabled": self.device_settings.get("buzzer_enabled", True),
            "buzzer_duration": self.device_settings.get("buzzer_duration", 40),
            "darkmode_mode": self.device_settings.get("darkmode_mode", "off"),
            "darkmode_start": self.device_settings.get("darkmode_start", "22:00"),
            "darkmode_end": self.device_settings.get("darkmode_end", "06:00")
        }
        return self.mqtt_publish("deskflow/display", json.dumps(hw_payload))

    def on_hardware_settings_ack(self, data: Dict[str, Any]) -> None:
        with self._config_lock:
            try:
                ack_ver = int(data.get("hardware_config_version", 0))
            except (ValueError, TypeError):
                logger.warning(f"[StationControl] Malformed hardware_settings_ack: {data}")
                return

            expected_ver = int(self.device_settings.get("hardware_config_version", 1))
            if ack_ver != expected_ver:
                logger.info(f"[StationControl] Ignored stale/mismatched hardware_settings_ack v{ack_ver} (expected v{expected_ver})")
                return

            status = str(data.get("status", "")).lower()
            if status == "applied":
                self.device_settings["applied_by_station"] = True
                self.device_settings["last_ack_error"] = None
                self._save_settings()
                logger.info(f"[StationControl] ESP32 confirmed applied hardware_config_version v{ack_ver}")
            else:
                err = data.get("error") or data.get("reason") or "Station rejected hardware settings"
                self.device_settings["applied_by_station"] = False
                self.device_settings["last_ack_error"] = str(err)
                self._save_settings()
                logger.warning(f"[StationControl] Station rejected hardware config v{ack_ver}: {err}")

    def on_hardware_settings_request(self, data: Optional[Dict[str, Any]] = None) -> None:
        with self._config_lock:
            logger.info(f"[StationControl] ESP32 requested hardware settings: {data}. Publishing authoritative settings (force=True).")
            self.publish_hardware_settings(force=True)

    def on_hardware_settings_update(self, data: Dict[str, Any]) -> None:
        """
        Handle device-originated physical button change requests from ESP32.
        Backend is the ONLY authority that commits changes and assigns hardware_config_version.
        Validates all fields strictly without silent coercion.
        Serializes updates under _config_lock, persists to disk first, then broadcasts authoritative configuration.
        """
        with self._config_lock:
            candidate: Dict[str, Any] = {}
            changed = False

            if "led_brightness" in data:
                try:
                    candidate["led_brightness"] = parse_strict_brightness(data["led_brightness"])
                    changed = True
                except ValueError as ve:
                    logger.warning(f"[StationControl] Rejected invalid led_brightness from device: {ve}")
                    self.publish_hardware_settings(force=True)
                    return

            if "buzzer_enabled" in data:
                try:
                    candidate["buzzer_enabled"] = parse_strict_bool(data["buzzer_enabled"], "buzzer_enabled")
                    changed = True
                except ValueError as ve:
                    logger.warning(f"[StationControl] Rejected invalid buzzer_enabled from device: {ve}")
                    self.publish_hardware_settings(force=True)
                    return

            if "buzzer_duration" in data:
                try:
                    candidate["buzzer_duration"] = parse_strict_buzzer_duration(data["buzzer_duration"])
                    changed = True
                except ValueError as ve:
                    logger.warning(f"[StationControl] Rejected invalid buzzer_duration from device: {ve}")
                    self.publish_hardware_settings(force=True)
                    return

            if "darkmode_mode" in data:
                try:
                    candidate["darkmode_mode"] = parse_strict_darkmode_mode(data["darkmode_mode"])
                    changed = True
                except ValueError as ve:
                    logger.warning(f"[StationControl] Rejected invalid darkmode_mode from device: {ve}")
                    self.publish_hardware_settings(force=True)
                    return

            if "darkmode_start" in data:
                try:
                    candidate["darkmode_start"] = validate_time_str(data["darkmode_start"], "darkmode_start")
                    changed = True
                except ValueError as ve:
                    logger.warning(f"[StationControl] Rejected invalid darkmode_start from device: {ve}")
                    self.publish_hardware_settings(force=True)
                    return

            if "darkmode_end" in data:
                try:
                    candidate["darkmode_end"] = validate_time_str(data["darkmode_end"], "darkmode_end")
                    changed = True
                except ValueError as ve:
                    logger.warning(f"[StationControl] Rejected invalid darkmode_end from device: {ve}")
                    self.publish_hardware_settings(force=True)
                    return

            if not changed:
                logger.warning(f"[StationControl] Empty or unrecognized hardware_settings_update from device: {data}")
                self.publish_hardware_settings(force=True)
                return

            # Apply candidate values
            self.device_settings.update(candidate)

            # Backend is the ONLY authority that increments hardware_config_version
            new_version = int(self.device_settings.get("hardware_config_version", 0)) + 1
            self.device_settings["hardware_config_version"] = new_version
            self.device_settings["applied_by_station"] = False
            self.device_settings["last_ack_error"] = None

            # Persist to disk BEFORE publishing (Requirement 6)
            self._save_settings()
            logger.info(f"[StationControl] Device change committed as v{new_version}: {candidate}")

            # Publish committed configuration to station
            self.publish_hardware_settings()

    def get_notes(self) -> List[Dict[str, Any]]:
        res = []
        for n in self.notes:
            item = dict(n)
            item["text"] = item.get("content", "")
            item["content"] = item.get("content", "")
            item["title"] = item.get("title", "")
            item["is_pinned"] = (item["id"] == self.active_note_id)
            res.append(item)
        return res

    def add_note(self, content: str, title: Optional[str] = None) -> Dict[str, Any]:
        content = content.strip()
        if not content:
            raise ValueError("Note content cannot be empty.")
        note_id = f"note_{int(time.time())}_{random.randint(1000, 9999)}"
        title = (title or "").strip()
        if not title:
            title = content[:30] + ("..." if len(content) > 30 else "")
        created_at = datetime.now(VN_TZ).isoformat()
        note = {
            "id": note_id,
            "title": title,
            "content": content,
            "created_at": created_at
        }
        self.notes.append(note)
        self._save_settings()
        self.sync_notes_to_station()
        item = dict(note)
        item["is_pinned"] = (item["id"] == self.active_note_id)
        return item

    def delete_note(self, note_id: str) -> bool:
        initial_len = len(self.notes)
        self.notes = [n for n in self.notes if n["id"] != note_id]
        if self.active_note_id == note_id:
            self.active_note_id = None
            self.mqtt_publish("deskflow/display", json.dumps({"action": "clear_sticky_note"}, ensure_ascii=False))
        if len(self.notes) < initial_len:
            self._save_settings()
            self.sync_notes_to_station()
            return True
        return False

    def pin_note_to_station(self, note_id: str) -> Dict[str, Any]:
        target = next((n for n in self.notes if n["id"] == note_id), None)
        if not target:
            raise ValueError(f"Note '{note_id}' not found.")
        self.active_note_id = note_id
        self._save_settings()
        clean_text = target["content"]
        self.sync_notes_to_station()
        self.mqtt_publish("deskflow/display", json.dumps({"action": "sticky_note", "note": clean_text, "id": note_id}, ensure_ascii=False))
        item = dict(target)
        item["is_pinned"] = True
        return item

    def unpin_sticky_note(self) -> bool:
        self.active_note_id = None
        self._save_settings()
        self.mqtt_publish("deskflow/display", json.dumps({"action": "clear_sticky_note"}, ensure_ascii=False))
        self.sync_notes_to_station()
        return True

    def set_sticky_note(self, note: str) -> Dict[str, Any]:
        # Backward compatibility: creates a note and pins it
        n = self.add_note(content=note)
        pinned = self.pin_note_to_station(n["id"])
        return {"success": True, "note": pinned["content"], "id": pinned["id"]}

    # --- Persistent Countdowns CRUD & Station Pinning ---
    def _parse_target_date(self, date_str: str) -> datetime:
        s = date_str.strip()
        now_vn = datetime.now(VN_TZ)
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d", "%d/%m/%Y %H:%M", "%d/%m/%Y"):
            try:
                dt = datetime.strptime(s, fmt)
                return dt.replace(tzinfo=VN_TZ)
            except ValueError:
                pass
        if "/" in s and len(s.split("/")) == 2:
            parts = s.split("/")
            d_p, m_p = int(parts[0]), int(parts[1])
            target_year = now_vn.year
            dt = datetime(target_year, m_p, d_p, 0, 0, 0, tzinfo=VN_TZ)
            if dt < now_vn:
                dt = datetime(target_year + 1, m_p, d_p, 0, 0, 0, tzinfo=VN_TZ)
            return dt
        raise ValueError(f"Unrecognized date format '{date_str}'. Supported: YYYY-MM-DD, DD/MM/YYYY, DD/MM.")

    def get_countdowns(self) -> List[Dict[str, Any]]:
        now_vn = datetime.now(VN_TZ)
        res = []
        for c in self.countdowns:
            item = dict(c)
            item["title"] = item.get("title", "")
            item["name"] = item.get("title", "")
            try:
                target_dt = datetime.fromisoformat(item["target_date"])
                diff = target_dt - now_vn
                total_seconds = int(diff.total_seconds())
                days_left = (target_dt.date() - now_vn.date()).days
                is_expired = total_seconds <= 0
                item["days_left"] = max(0, days_left)
                item["hours_left"] = max(0, total_seconds // 3600)
                item["is_expired"] = is_expired
            except Exception:
                item["days_left"] = 0
                item["is_expired"] = True
            item["is_pinned"] = (item["id"] == self.active_countdown_id)
            item["is_active_on_station"] = (item["id"] == self.active_countdown_id)
            res.append(item)
        return res

    def add_countdown(self, title: str, target_date_str: str) -> Dict[str, Any]:
        title = title.strip()
        if not title:
            raise ValueError("Countdown title cannot be empty.")
        target_dt = self._parse_target_date(target_date_str)
        cid = f"cd_{int(time.time())}_{random.randint(1000, 9999)}"
        cd = {
            "id": cid,
            "title": title,
            "target_date": target_dt.isoformat(),
            "created_at": datetime.now(VN_TZ).isoformat()
        }
        self.countdowns.append(cd)
        self._save_settings()
        self.sync_countdowns_to_station()
        return next(c for c in self.get_countdowns() if c["id"] == cid)

    def delete_countdown(self, countdown_id: str) -> bool:
        initial_len = len(self.countdowns)
        self.countdowns = [c for c in self.countdowns if c["id"] != countdown_id]
        if self.active_countdown_id == countdown_id:
            self.active_countdown_id = None
            self.mqtt_publish("deskflow/display", json.dumps({"action": "clear_countdown"}, ensure_ascii=False))
        if len(self.countdowns) < initial_len:
            self._save_settings()
            self.sync_countdowns_to_station()
            return True
        return False

    def set_active_countdown_on_station(self, countdown_id: str) -> Dict[str, Any]:
        items = self.get_countdowns()
        target = next((c for c in items if c["id"] == countdown_id), None)
        if not target:
            raise ValueError(f"Countdown '{countdown_id}' not found.")
        self.active_countdown_id = countdown_id
        self._save_settings()
        
        payload = {
            "action": "exam_countdown",
            "id": countdown_id,
            "name": clean_ascii(target["title"]),
            "days_left": target["days_left"],
            "is_expired": target["is_expired"]
        }
        self.sync_countdowns_to_station()
        self.mqtt_publish("deskflow/display", json.dumps(payload, ensure_ascii=False))
        target["is_active_on_station"] = True
        return target

    def set_exam_countdown(self, name: str, date_str: str) -> Dict[str, Any]:
        cd = self.add_countdown(title=name, target_date_str=date_str)
        pinned = self.set_active_countdown_on_station(cd["id"])
        return {
            "success": True,
            "name": name,
            "date": date_str.strip(),
            "days_left": pinned["days_left"],
            "id": pinned["id"]
        }

    def generate_groq_quote(self, topic: Optional[str] = "học tập và kiên trì", max_chars: int = 75) -> Dict[str, Any]:
        char_limit = max(20, min(150, max_chars or 75))
        topic_str = topic or "học tập và kiên trì"
        quote = "Kien tri hom nay, thanh cong ngay mai!"

        if self._groq_client:
            try:
                completion = self._groq_client.chat.completions.create(
                    model="openai/gpt-oss-20b",
                    messages=[
                        {
                            "role": "system",
                            "content": (
                                "Bạn là trợ lý tạo động lực DeskFlow. Hãy viết đúng 1 câu danh ngôn ngắn gọn tạo cảm hứng bằng tiếng Việt "
                                f"(tối đa {char_limit} ký tự). Chỉ trả về nội dung câu nói, không dùng ngoặc kép, không thêm lời dẫn."
                            )
                        },
                        {"role": "user", "content": f"Chủ đề: {topic_str}"}
                    ],
                    temperature=0.7,
                    max_completion_tokens=1024,
                    reasoning_effort="low"
                )
                raw_quote = completion.choices[0].message.content
                if raw_quote:
                    quote = raw_quote.strip().replace('"', '').replace('“', '').replace('”', '')
            except Exception as e:
                logger.warning(f"[StationControl] Groq quote error: {e}. Using fallback.")

        clean_q = quote
        self.mqtt_publish("deskflow/quote", json.dumps({"action": "quote_update", "quote": clean_q}, ensure_ascii=False))
        return {
            "success": True,
            "quote": quote,
            "topic": topic_str,
            "char_limit": char_limit
        }

    def start_pomodoro_timer(self, duration: str, note: str = "Tập trung học") -> Dict[str, Any]:
        d_clean = duration.strip().lower()
        total_seconds = int(d_clean[:-1]) * 60 if d_clean.endswith("m") else (
            int(d_clean[:-1]) * 3600 if d_clean.endswith("h") else int(d_clean) * 60
        )
        payload = {
            "action": "start_timer",
            "seconds": total_seconds,
            "label": duration,
            "note": note
        }
        self.mqtt_publish(getattr(config, "TOPIC_TIMER", "deskflow/timer"), json.dumps(payload, ensure_ascii=False))
        return {
            "success": True,
            "duration": duration,
            "total_seconds": total_seconds,
            "note": note
        }

    async def schedule_alarm(self, time_str: str) -> Dict[str, Any]:
        parts = time_str.strip().split(":")
        target_h = int(parts[0])
        target_m = int(parts[1])

        now_vn = datetime.now(VN_TZ)
        target_time = now_vn.replace(hour=target_h, minute=target_m, second=0, microsecond=0)
        if target_time <= now_vn:
            target_time += timedelta(days=1)

        delay_seconds = (target_time - now_vn).total_seconds()
        n1 = random.randint(10, 50)
        n2 = random.randint(10, 50)
        correct_ans = n1 + n2
        self.device_status["current_math_answer"] = str(correct_ans)
        math_q = f"{n1} + {n2}"

        async def _wait_and_ring():
            await asyncio.sleep(delay_seconds)
            self.device_status["math_active"] = True
            await alarm_engine.trigger_alarm(question=math_q, solution=correct_ans)

        asyncio.create_task(_wait_and_ring())

        mins_left = int(delay_seconds // 60)
        secs_left = int(delay_seconds % 60)
        return {
            "success": True,
            "target_time": f"{target_h:02d}:{target_m:02d}",
            "delay_seconds": int(delay_seconds),
            "remaining": f"{mins_left}m {secs_left}s"
        }

    def _audio_dispatch_context(self) -> Dict[str, Any]:
        ext_spk = bool(self.device_status.get("external_speaker", False))
        return {
            "station_online": self.is_station_online(),
            "external_speaker": ext_spk,
            "audio_output_mode": "speaker_i2s" if ext_spk else "buzzer",
            "buzzer_enabled": bool(
                self.device_status.get("buzzer_enabled", self.device_settings.get("buzzer_enabled", True))
            ),
            "audio_muted": bool(self.device_status.get("audio_muted", False)),
        }

    async def _dispatch_audio_with_ack(
        self,
        command: str,
        is_stop: bool,
        dispatch_coro,
        wait_ack_timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Dispatches an audio MQTT command and optionally awaits hardware ACK confirmation."""
        cmd_id = uuid.uuid4().hex[:12]
        ctx = self._audio_dispatch_context()
        # Only block awaiting live ESP32 ACK when connected to a real paho MQTT client and station is online,
        # or when caller explicitly specifies wait_ack_timeout > 0 (e.g. ACK correlation tests).
        should_wait = False
        timeout_sec = 0.0
        if wait_ack_timeout is not None:
            should_wait = wait_ack_timeout > 0.0
            timeout_sec = float(wait_ack_timeout)
        elif (
            ctx["station_online"]
            and self._mqtt_client is not None
            and getattr(type(self._mqtt_client), "__module__", "").startswith("paho.mqtt")
        ):
            should_wait = True
            timeout_sec = 2.0

        waiter_entry: Optional[Dict[str, Any]] = None
        if should_wait:
            loop = asyncio.get_running_loop()
            ev = asyncio.Event()
            waiter_entry = {"loop": loop, "event": ev, "command": command, "ack": None}
            with self._config_lock:
                self._audio_ack_waiters[cmd_id] = waiter_entry

        try:
            res = await dispatch_coro(cmd_id)
        except Exception:
            if waiter_entry is not None:
                with self._config_lock:
                    self._audio_ack_waiters.pop(cmd_id, None)
            raise

        ack_data: Optional[Dict[str, Any]] = None
        if waiter_entry is not None:
            try:
                await asyncio.wait_for(waiter_entry["event"].wait(), timeout=timeout_sec)
                ack_data = waiter_entry.get("ack")
            except asyncio.TimeoutError:
                ack_data = None
            finally:
                with self._config_lock:
                    self._audio_ack_waiters.pop(cmd_id, None)

        ctx = self._audio_dispatch_context()
        acked = ack_data is not None
        ack_ok = bool(ack_data.get("ok")) if ack_data is not None else None
        ack_detail = str(ack_data.get("detail") or "") if ack_data is not None else ""
        error_code: Optional[str] = None

        if not ctx["station_online"]:
            playback_state = "failed"
            error_code = "station_offline"
        elif acked:
            if ack_ok:
                playback_state = "stopped" if is_stop else "playing"
            else:
                playback_state = "failed"
                error_code = ack_detail or "hardware_rejected"
        elif should_wait:
            playback_state = "failed"
            error_code = "ack_timeout"
        else:
            if not is_stop and (not ctx["buzzer_enabled"] or ctx["audio_muted"]):
                playback_state = "failed"
                error_code = "audio_muted" if ctx["audio_muted"] else "buzzer_muted"
            else:
                playback_state = "stopped" if is_stop else "playing"

        return {
            **res,
            **ctx,
            "cmd_id": cmd_id,
            "acked": acked,
            "ack_ok": ack_ok,
            "ack_detail": ack_detail,
            "playback_state": playback_state,
            "error": error_code,
        }

    async def trigger_buzz(self, duration_ms: int = 250, wait_ack_timeout: Optional[float] = None) -> Dict[str, Any]:
        dur = max(50, min(5000, duration_ms))
        res = await self._dispatch_audio_with_ack(
            "buzz",
            is_stop=False,
            dispatch_coro=lambda cid: alarm_engine.trigger_buzz(duration=dur, cmd_id=cid),
            wait_ack_timeout=wait_ack_timeout,
        )
        res["duration_ms"] = dur
        return res

    async def play_morse(self, pattern: str, unit_ms: int = 60, freq: int = 1000, wait_ack_timeout: Optional[float] = None) -> Dict[str, Any]:
        return await self._dispatch_audio_with_ack(
            "morse_play",
            is_stop=False,
            dispatch_coro=lambda cid: alarm_engine.play_morse(pattern=pattern, unit_ms=unit_ms, freq=freq, cmd_id=cid),
            wait_ack_timeout=wait_ack_timeout,
        )

    async def stop_morse(self, wait_ack_timeout: Optional[float] = None) -> Dict[str, Any]:
        return await self._dispatch_audio_with_ack(
            "morse_stop",
            is_stop=True,
            dispatch_coro=lambda cid: alarm_engine.stop_morse(cmd_id=cid),
            wait_ack_timeout=wait_ack_timeout,
        )

    async def play_melody(self, notes: Optional[List[List[int]]] = None, title: str = "Melody", wait_ack_timeout: Optional[float] = None) -> Dict[str, Any]:
        return await self._dispatch_audio_with_ack(
            "melody_play",
            is_stop=False,
            dispatch_coro=lambda cid: alarm_engine.play_melody(notes=notes, title=title, cmd_id=cid),
            wait_ack_timeout=wait_ack_timeout,
        )

    async def stop_melody(self, wait_ack_timeout: Optional[float] = None) -> Dict[str, Any]:
        return await self._dispatch_audio_with_ack(
            "melody_stop",
            is_stop=True,
            dispatch_coro=lambda cid: alarm_engine.stop_melody(cmd_id=cid),
            wait_ack_timeout=wait_ack_timeout,
        )

    async def emergency_stop_audio(self, wait_ack_timeout: Optional[float] = None) -> Dict[str, Any]:
        return await self._dispatch_audio_with_ack(
            "stop_alarm",
            is_stop=True,
            dispatch_coro=lambda cid: alarm_engine.emergency_stop(cmd_id=cid),
            wait_ack_timeout=wait_ack_timeout,
        )

    async def trigger_test_alarm(self, wait_ack_timeout: Optional[float] = None) -> Dict[str, Any]:
        a = random.randint(10, 40)
        b = random.randint(10, 40)
        question = f"{a} + {b} = ?"
        solution = a + b
        self.device_status["math_active"] = True
        self.device_status["current_math_answer"] = str(solution)
        res = await self._dispatch_audio_with_ack(
            "math_alarm_trigger",
            is_stop=False,
            dispatch_coro=lambda cid: alarm_engine.trigger_alarm(question=question, solution=solution, cmd_id=cid),
            wait_ack_timeout=wait_ack_timeout,
        )
        res["question"] = question
        return res

    def get_selected_display_device(self) -> Dict[str, Any]:
        with self._config_lock:
            return {
                "success": True,
                "selected_device_id": self.selected_display_device_id
            }

    def set_selected_display_device(self, device_id: Optional[str]) -> Dict[str, Any]:
        with self._config_lock:
            self.selected_display_device_id = str(device_id).strip() if device_id else None
            self._save_settings()
            return {
                "success": True,
                "selected_device_id": self.selected_display_device_id
            }

    def rename_device(self, device_id: str, new_name: str) -> bool:
        with self._config_lock:
            did = str(device_id).strip()
            name = str(new_name).strip()
            if not name or not did:
                return False
            if did in self._device_telemetry:
                self._device_telemetry[did]["device_name"] = name
            if self.laptop_status.get("device_id") == did or self.selected_display_device_id == did:
                self.laptop_status["device_name"] = name
            return True

    def report_device_telemetry(self, device_id: str, device_name: str, metrics: Dict[str, Any]) -> Dict[str, Any]:
        with self._config_lock:
            now = time.time()
            clean_metrics = {
                "cpu": float(metrics.get("cpu", 0.0) or 0.0),
                "ram_pct": float(metrics.get("ram_pct", metrics.get("ram", 0.0)) or 0.0),
                "battery": int(metrics.get("battery", metrics.get("battery_pct", 0)) or 0),
                "temp": float(metrics.get("temp", metrics.get("temperature", 0.0)) or 0.0),
                "gpu": float(metrics.get("gpu", metrics.get("gpu_pct", 0.0)) or 0.0),
                "timestamp": float(metrics.get("timestamp", now) or now),
                "last_seen": now,
                "device_id": str(device_id),
                "device_name": str(device_name),
            }
            self._device_telemetry[str(device_id)] = clean_metrics
            # If no valid device selected yet, default to this reporting device
            if not self.selected_display_device_id or self.selected_display_device_id in ("unknown", "unpaired_computer"):
                self.selected_display_device_id = str(device_id)
            return {"success": True, "device_id": str(device_id), "timestamp": now}

    def get_active_telemetry(self) -> Dict[str, Any]:
        with self._config_lock:
            now = time.time()
            selected_id = self.selected_display_device_id
            selected_data = None
            is_online = False

            if selected_id and selected_id in self._device_telemetry:
                entry = self._device_telemetry[selected_id]
                if (now - entry.get("last_seen", 0)) <= 15.0:
                    is_online = True
                    selected_data = dict(entry)
                    selected_data["online"] = True
                else:
                    selected_data = dict(entry)
                    selected_data["online"] = False

            if not selected_data and self._device_telemetry:
                latest = max(self._device_telemetry.values(), key=lambda x: x.get("last_seen", 0), default=None)
                if latest:
                    is_online = (now - latest.get("last_seen", 0)) <= 15.0
                    selected_data = dict(latest)
                    selected_data["online"] = is_online
                    selected_id = latest.get("device_id")

            return {
                "success": True,
                "selected_device_id": selected_id,
                "is_online": is_online,
                "metrics": selected_data,
                "all_devices": {
                    d_id: {**d_val, "online": (now - d_val.get("last_seen", 0)) <= 15.0}
                    for d_id, d_val in self._device_telemetry.items()
                }
            }

    def get_alarms(self) -> List[Dict[str, Any]]:
        with self._config_lock:
            return list(self.alarms)

    def save_alarm(self, alarm_data: Dict[str, Any]) -> Dict[str, Any]:
        with self._config_lock:
            alarm_id = str(alarm_data.get("id") or uuid.uuid4())
            alarm_obj = {
                "id": alarm_id,
                "time": str(alarm_data.get("time", "07:00")),
                "label": str(alarm_data.get("label", "Alarm")),
                "enabled": bool(alarm_data.get("enabled", True)),
                "repeat_days": list(alarm_data.get("repeat_days", [])),
                "buzzer_duration": int(alarm_data.get("buzzer_duration", 250)),
                "math_challenge": bool(alarm_data.get("math_challenge", True)),
                "updated_at": int(time.time())
            }
            idx = next((i for i, a in enumerate(self.alarms) if a.get("id") == alarm_id), None)
            if idx is not None:
                self.alarms[idx] = alarm_obj
            else:
                self.alarms.append(alarm_obj)
            self._save_settings()
            return alarm_obj

    def delete_alarm(self, alarm_id: str) -> bool:
        with self._config_lock:
            initial_len = len(self.alarms)
            self.alarms = [a for a in self.alarms if a.get("id") != alarm_id]
            if len(self.alarms) != initial_len:
                self._save_settings()
                return True
            return False

    def toggle_alarm(self, alarm_id: str, enabled: Optional[bool] = None) -> Optional[Dict[str, Any]]:
        with self._config_lock:
            for a in self.alarms:
                if a.get("id") == alarm_id:
                    if enabled is None:
                        a["enabled"] = not a.get("enabled", True)
                    else:
                        a["enabled"] = bool(enabled)
                    a["updated_at"] = int(time.time())
                    self._save_settings()
                    return a
            return None

    # --- Shopee LED Strip Effects & Ambient Cover Sync ---
    SUPPORTED_LED_EFFECTS = ("solid", "rainbow", "breathing", "chase", "police", "sparkle", "fire", "strobe", "ambient", "clock")

    def set_lamp_effect(
        self,
        effect: str,
        speed: Optional[int] = None,
        color: Optional[str] = None,
        rgb: Optional[bool] = None,
        color2: Optional[str] = None,
        gradient: Optional[bool] = None,
    ) -> Dict[str, Any]:
        eff = str(effect or "solid").strip().lower()
        if eff not in self.SUPPORTED_LED_EFFECTS:
            raise ValueError(f"Invalid led_effect '{eff}'. Supported: {self.SUPPORTED_LED_EFFECTS}")
        with self._config_lock:
            spd = self.device_settings.get("led_speed", 50) if speed is None else max(5, min(100, int(speed)))
            if eff == "rainbow" and rgb is None:
                eff = "solid"
                rgb_val = True
                grad_val = False
            elif rgb is not None:
                rgb_val = bool(rgb)
                if rgb_val and gradient is None:
                    grad_val = False
                else:
                    grad_val = (
                        bool(gradient)
                        if gradient is not None
                        else bool(self.device_settings.get("led_gradient", False))
                    )
            elif color:
                rgb_val = False
                grad_val = (
                    bool(gradient)
                    if gradient is not None
                    else bool(self.device_settings.get("led_gradient", False))
                )
            else:
                rgb_val = bool(self.device_settings.get("led_rgb", False))
                grad_val = (
                    bool(gradient)
                    if gradient is not None
                    else bool(self.device_settings.get("led_gradient", False))
                )

            if grad_val:
                rgb_val = False
            elif rgb_val:
                grad_val = False
            hex2_val = (
                self._normalize_hex_color(color2)
                if color2
                else str(self.device_settings.get("lamp_color2") or "#000000")
            )
            self.device_settings["led_effect"] = eff
            self.device_settings["led_speed"] = spd
            self.device_settings["led_rgb"] = rgb_val
            self.device_settings["led_gradient"] = grad_val
            self.device_settings["lamp_color2"] = hex2_val
            if eff != "ambient":
                self.device_settings["ambient_sync_enabled"] = False
            self._save_settings()
        if color:
            self.set_lamp_color(color, hex_color2=hex2_val, gradient=grad_val)
        payload = {
            "action": "led_effect",
            "effect": eff,
            "speed": spd,
            "rgb": rgb_val,
            "gradient": grad_val,
            "hex2": hex2_val,
        }
        msg = json.dumps(payload)
        self.mqtt_publish("deskflow/display", msg)
        self.mqtt_publish("deskflow/hardware", msg)
        return {
            "success": True,
            "led_effect": eff,
            "led_speed": spd,
            "led_rgb": rgb_val,
            "led_gradient": grad_val,
            "lamp_color2": hex2_val,
        }

    def set_ambient_sync(self, enabled: bool) -> Dict[str, Any]:
        with self._config_lock:
            self.device_settings["ambient_sync_enabled"] = bool(enabled)
            if enabled:
                self.device_settings["led_effect"] = "ambient"
            elif self.device_settings.get("led_effect") == "ambient":
                self.device_settings["led_effect"] = "solid"
            self._save_settings()
        if not enabled:
            self.set_lamp_effect("solid")
        return {"success": True, "ambient_sync_enabled": bool(enabled)}

    # --- ESP32 OTA Firmware Management ---
    def _load_ota_metadata(self) -> None:
        meta_path = os.path.join(self._ota_dir, "ota_meta.json")
        bin_path = os.path.join(self._ota_dir, "firmware_latest.bin")
        try:
            if os.path.exists(meta_path) and os.path.exists(bin_path):
                with open(meta_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                self._ota_status.update(saved)
                self._ota_status["has_firmware"] = True
        except Exception as e:
            logger.warning(f"[OTA] Could not read ota_meta.json: {e}")

    def _variant_ota_dir(self, variant: str) -> str:
        return os.path.join(self._ota_dir, "variants", variant)

    def get_ota_firmware_path(self, requested_variant: Optional[str] = None) -> Optional[str]:
        if requested_variant:
            norm = ota_variants.normalize_variant(requested_variant)
            if norm:
                vpath = os.path.join(self._variant_ota_dir(norm), "firmware.bin")
                if os.path.exists(vpath):
                    return vpath
        bin_path = os.path.join(self._ota_dir, "firmware_latest.bin")
        return bin_path if os.path.exists(bin_path) else None

    def get_ota_manifest_path(self, requested_variant: Optional[str] = None) -> Optional[str]:
        if requested_variant:
            spec, _ = self.get_station_ota_target(requested_variant=requested_variant)
            vpath = os.path.join(self._variant_ota_dir(spec.variant), "manifest.txt")
            if os.path.exists(vpath):
                return vpath
            manifest_path = os.path.join(self._ota_dir, "manifest_latest.txt")
            if not os.path.exists(manifest_path):
                return None
            cached_var = self._ota_status.get("firmware_variant")
            if cached_var and cached_var != spec.variant:
                raise OtaCompatibilityError(
                    "cached_variant_mismatch",
                    f"Cached OTA manifest is for '{cached_var}', not requested variant '{spec.variant}'.",
                    {"cached_variant": cached_var, "requested_variant": spec.variant},
                )
            return manifest_path
        manifest_path = os.path.join(self._ota_dir, "manifest_latest.txt")
        return manifest_path if os.path.exists(manifest_path) else None

    def save_ota_manifest(
        self,
        manifest_bytes: bytes,
        spec: ota_variants.FirmwareVariantSpec,
        expected_sha256: str,
        expected_size_bytes: int,
    ) -> Dict[str, Any]:
        verified_manifest = ota_variants.parse_and_verify_signed_manifest(
            manifest_bytes=manifest_bytes,
            spec=spec,
            expected_sha256=expected_sha256,
            expected_size_bytes=expected_size_bytes,
        )
        os.makedirs(self._ota_dir, exist_ok=True)
        manifest_path = os.path.join(self._ota_dir, "manifest_latest.txt")
        with open(manifest_path, "wb") as f:
            f.write(manifest_bytes)
        vdir = self._variant_ota_dir(spec.variant)
        os.makedirs(vdir, exist_ok=True)
        with open(os.path.join(vdir, "manifest.txt"), "wb") as f:
            f.write(manifest_bytes)
        meta_path = os.path.join(self._ota_dir, "ota_meta.json")
        self._ota_status.update({
            "has_signed_manifest": True,
            "manifest_key_id": verified_manifest["key_id"],
            "manifest_security_version": verified_manifest["security_version"],
            "manifest_issued_at": verified_manifest["issued_at"],
            "manifest_expires_at": verified_manifest["expires_at"],
        })
        if os.path.exists(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                meta.update({
                    "has_signed_manifest": True,
                    "manifest_key_id": verified_manifest["key_id"],
                    "manifest_security_version": verified_manifest["security_version"],
                    "manifest_issued_at": verified_manifest["issued_at"],
                    "manifest_expires_at": verified_manifest["expires_at"],
                })
                with open(meta_path, "w", encoding="utf-8") as f:
                    json.dump(meta, f, indent=2)
            except Exception:
                pass
        return verified_manifest

    def set_station_ota_target(self, variant: str) -> Dict[str, Any]:
        """Persists the intended hardware firmware variant in station_settings.json."""
        spec, _ = ota_variants.detect_station_variant(requested_variant=variant)
        with self._config_lock:
            self.device_settings["ota_firmware_variant"] = spec.variant
            self.device_settings["ota_target_mcu"] = spec.target_mcu
            self.device_settings["ota_external_speaker"] = spec.requires_external_speaker
            self.device_settings["ota_airplay"] = spec.requires_airplay
            self._save_settings()
        return {
            "firmware_variant": spec.variant,
            "target_mcu": spec.target_mcu,
            "chip_id": spec.chip_id,
            "partition_layout": spec.partition_layout,
            "max_slot_bytes": spec.max_slot_bytes,
            "description": spec.description,
        }

    def get_station_ota_target(self, requested_variant: Optional[str] = None) -> Tuple[ota_variants.FirmwareVariantSpec, str]:
        return ota_variants.detect_station_variant(
            device_status=self.device_status,
            device_settings=self.device_settings,
            requested_variant=requested_variant,
        )

    def validate_cached_ota_firmware(self, requested_variant: Optional[str] = None) -> Dict[str, Any]:
        """Re-verifies the cached firmware binary on disk against the target station hardware."""
        spec, source = self.get_station_ota_target(requested_variant=requested_variant)
        bin_path = self.get_ota_firmware_path(requested_variant=spec.variant)
        if not bin_path:
            raise FileNotFoundError("no_firmware_uploaded")
        with open(bin_path, "rb") as f:
            binary_data = f.read()
        meta_for_var = dict(self._ota_status)
        vmeta_path = os.path.join(self._variant_ota_dir(spec.variant), "meta.json")
        if os.path.exists(vmeta_path) and os.path.dirname(bin_path) == self._variant_ota_dir(spec.variant):
            try:
                with open(vmeta_path, "r", encoding="utf-8") as mf:
                    meta_for_var.update(json.load(mf))
            except Exception:
                pass
        expected_sha = meta_for_var.get("sha256")
        verified = ota_variants.validate_firmware_for_variant(
            binary_data=binary_data,
            spec=spec,
            filename=str(meta_for_var.get("filename") or ""),
            expected_sha256=expected_sha if isinstance(expected_sha, str) and len(expected_sha) == 64 else None,
            station_ota_slot_bytes=self.device_status.get("ota_slot_bytes"),
        )
        return {"spec": spec, "detection_source": source, "verified": verified}

    def save_ota_firmware(
        self,
        binary_data: bytes,
        version: str = "2.1.0",
        filename: str = "firmware.bin",
        variant: Optional[str] = None,
        expected_sha256: Optional[str] = None,
        sha256_source: Optional[str] = None,
    ) -> Dict[str, Any]:
        spec, detection_source = self.get_station_ota_target(requested_variant=variant)
        verified = ota_variants.validate_firmware_for_variant(
            binary_data=binary_data,
            spec=spec,
            filename=filename,
            expected_sha256=expected_sha256,
            station_ota_slot_bytes=self.device_status.get("ota_slot_bytes"),
        )
        os.makedirs(self._ota_dir, exist_ok=True)
        bin_path = os.path.join(self._ota_dir, "firmware_latest.bin")
        meta_path = os.path.join(self._ota_dir, "ota_meta.json")
        with open(bin_path, "wb") as f:
            f.write(binary_data)
        vdir = self._variant_ota_dir(spec.variant)
        os.makedirs(vdir, exist_ok=True)
        with open(os.path.join(vdir, "firmware.bin"), "wb") as f:
            f.write(binary_data)
        meta = {
            "has_firmware": True,
            "version": (version or "2.1.0").strip(),
            "filename": filename,
            "sha256": verified["sha256"],
            "sha256_verified": bool(verified["sha256_verified"]),
            "sha256_source": sha256_source or ("caller" if expected_sha256 else "computed_on_upload"),
            "size_bytes": verified["size_bytes"],
            "target_mcu": verified["target_mcu"],
            "chip_id": verified["chip_id"],
            "firmware_variant": verified["firmware_variant"],
            "partition_layout": verified["partition_layout"],
            "max_slot_bytes": verified["max_slot_bytes"],
            "idf_ver": verified["idf_ver"],
            "detection_source": detection_source,
            "uploaded_at": int(time.time()),
        }
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)
        with open(os.path.join(vdir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)
        self._ota_status.update(meta)
        return dict(self._ota_status)

    def get_ota_status(self) -> Dict[str, Any]:
        snap = self.get_station_snapshot()
        detected_hw: Optional[Dict[str, Any]] = None
        cached_compatible = False
        compatibility_error: Optional[str] = None
        try:
            spec, source = self.get_station_ota_target()
            detected_hw = {
                "firmware_variant": spec.variant,
                "target_mcu": spec.target_mcu,
                "chip_id": spec.chip_id,
                "partition_layout": spec.partition_layout,
                "max_slot_bytes": spec.max_slot_bytes,
                "requires_external_speaker": spec.requires_external_speaker,
                "requires_airplay": spec.requires_airplay,
                "detection_source": source,
            }
            if self.get_ota_firmware_path():
                try:
                    self.validate_cached_ota_firmware(requested_variant=spec.variant)
                    cached_compatible = True
                except OtaCompatibilityError as ce:
                    cached_compatible = False
                    compatibility_error = f"{ce.code}: {ce.message}"
        except OtaCompatibilityError as ce:
            compatibility_error = f"{ce.code}: {ce.message}"

        progress = self._ota_status.get("station_progress")
        verification_note: Optional[str] = None
        if progress == "failed:verification_unavailable":
            verification_note = (
                "Station firmware intentionally blocks unsigned legacy MQTT OTA "
                "(failed:verification_unavailable) until signed ECDSA P-256 manifest provisioning "
                "is configured; use verified USB/esptool app-only flashing with the matched binary."
            )

        station_fw = str(snap.get("fw_version") or "2.0.3")
        latest_ver = str(self._ota_status.get("latest_version") or self._ota_status.get("version") or "")
        update_available = bool(latest_ver and self._parse_semver(latest_ver) > self._parse_semver(station_fw))
        target_variant = detected_hw["firmware_variant"] if detected_hw else None
        has_manifest = bool(self.get_ota_manifest_path(requested_variant=target_variant) and self._ota_status.get("has_signed_manifest"))

        return {
            **self._ota_status,
            "station_fw_version": station_fw,
            "latest_version": latest_ver or None,
            "update_available": update_available,
            "release_notes": self._ota_status.get("release_notes") or "",
            "release_url": self._ota_status.get("release_url") or "",
            "station_online": bool(snap.get("station_online", False)),
            "detected_hardware": detected_hw,
            "cached_binary_compatible": cached_compatible,
            "compatibility_error": compatibility_error,
            "available_variants": list(FIRMWARE_VARIANTS.keys()),
            "has_signed_manifest": has_manifest,
            "ota_trust_root_key_id": ota_variants.DESKFLOW_OTA_TRUST_ROOT_KEY_ID,
            "ota_verification_mode": "ecdsa_p256_manifest_v1" if has_manifest else "signed_manifest_required",
            "ota_verification_note": verification_note,
        }

    def trigger_ota_flash(
        self,
        public_base_url: str = "https://df.api.thetechdude.io.vn",
        variant: Optional[str] = None,
    ) -> Dict[str, Any]:
        validation = self.validate_cached_ota_firmware(requested_variant=variant)
        verified = validation["verified"]
        ver = self._ota_status.get("version") or "2.1.0"
        url = f"{public_base_url.rstrip('/')}/api/app/control/ota/firmware.bin?v={ver}&t={int(time.time())}"
        payload = {
            "action": "ota_update",
            "url": url,
            "version": ver,
            "target_mcu": verified["target_mcu"],
            "chip_id": verified["chip_id"],
            "firmware_variant": verified["firmware_variant"],
            "sha256": verified["sha256"],
            "size_bytes": verified["size_bytes"],
        }
        ok = self.mqtt_publish("deskflow/display", json.dumps(payload))
        self._ota_status["last_flash_at"] = int(time.time())
        self._ota_status["station_progress"] = "dispatched"
        self._ota_status["station_progress_stage"] = "checking"
        self._ota_status["station_progress_percent"] = 0
        self._ota_status["station_progress_detail"] = "dispatched"
        self._ota_status["station_progress_at"] = int(time.time())
        has_manifest = bool(self.get_ota_manifest_path(requested_variant=verified["firmware_variant"]))
        return {
            "success": ok,
            "url": url,
            "version": ver,
            "filename": self._ota_status.get("filename"),
            "target_mcu": verified["target_mcu"],
            "chip_id": verified["chip_id"],
            "firmware_variant": verified["firmware_variant"],
            "sha256": verified["sha256"],
            "size_bytes": verified["size_bytes"],
            "has_signed_manifest": has_manifest,
            "ota_verification_mode": "ecdsa_p256_manifest_v1" if has_manifest else "signed_manifest_required",
        }

    def record_ota_progress(
        self,
        status: str,
        stage: Optional[str] = None,
        percent: Optional[int] = None,
        detail: Optional[str] = None,
    ) -> None:
        self._ota_status["station_progress"] = status
        inferred_stage = stage
        inferred_pct = percent
        if not inferred_stage:
            if status.startswith("downloading:"):
                inferred_stage = "downloading"
                m = re.search(r"(\d+)", status)
                if m and inferred_pct is None:
                    inferred_pct = max(0, min(100, int(m.group(1))))
            elif status in ("verifying_manifest", "checking"):
                inferred_stage = "checking"
            elif status in ("verifying_sha256", "verifying"):
                inferred_stage = "verifying"
                if inferred_pct is None:
                    inferred_pct = 100
            elif status in ("installing", "applied"):
                inferred_stage = "installing"
                if inferred_pct is None:
                    inferred_pct = 100
            elif status == "rebooting":
                inferred_stage = "rebooting"
                if inferred_pct is None:
                    inferred_pct = 100
            elif status.startswith("failed:"):
                inferred_stage = "failed"
        self._ota_status["station_progress_stage"] = inferred_stage
        self._ota_status["station_progress_percent"] = inferred_pct
        self._ota_status["station_progress_detail"] = detail or status
        self._ota_status["station_progress_at"] = int(time.time())
        try:
            self.broadcast_sse_event("ota_progress", {
                "status": status,
                "stage": inferred_stage,
                "percent": inferred_pct,
                "detail": detail or status,
                "timestamp": self._ota_status["station_progress_at"],
            })
        except Exception:
            pass

    @staticmethod
    def _parse_semver(ver: Optional[str]) -> tuple:
        parts = re.findall(r"\d+", str(ver or "0"))
        nums = [int(p) for p in parts[:3]]
        while len(nums) < 3:
            nums.append(0)
        return tuple(nums)

    @staticmethod
    def _get_github_token() -> str:
        tok = (
            os.getenv("GITHUB_TOKEN")
            or os.getenv("GH_TOKEN")
            or getattr(config, "GITHUB_TOKEN", None)
            or ""
        ).strip()
        if tok:
            return tok
        try:
            hosts_path = os.path.expanduser("~/.config/gh/hosts.yml")
            if os.path.exists(hosts_path):
                with open(hosts_path, "r", encoding="utf-8") as f:
                    for line in f:
                        s = line.strip()
                        if s.startswith("oauth_token:"):
                            return s.split(":", 1)[1].strip().strip('"').strip("'")
        except Exception:
            pass
        try:
            import subprocess
            out = subprocess.check_output(["gh", "auth", "token"], timeout=3.0, stderr=subprocess.DEVNULL)
            return out.decode("utf-8", errors="ignore").strip()
        except Exception:
            return ""

    async def _download_github_asset(self, client: httpx.AsyncClient, asset: Dict[str, Any], gh_tok: str) -> bytes:
        asset_api_url = str(asset.get("url") or asset.get("browser_download_url"))
        dl_headers: Dict[str, str] = {
            "Accept": "application/octet-stream",
            "User-Agent": "DeskFlow-OTA-Updater/4.0",
        }
        if gh_tok:
            dl_headers["Authorization"] = f"Bearer {gh_tok}"
        dl_resp = await client.get(asset_api_url, headers=dl_headers)
        if dl_resp.status_code in (301, 302, 303, 307, 308) and dl_resp.headers.get("location"):
            dl_resp = await client.get(
                dl_resp.headers["location"],
                headers={"User-Agent": "DeskFlow-OTA-Updater/4.0"},
                follow_redirects=True,
            )
        if dl_resp.status_code != 200:
            raise RuntimeError(f"firmware_download_failed_http_{dl_resp.status_code}")
        return dl_resp.content

    async def check_and_pull_latest_ota(
        self,
        auto_pull: bool = True,
        auto_flash: bool = True,
        force: bool = False,
        public_base_url: str = "https://df.api.thetechdude.io.vn",
        variant: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Checks GitHub Releases (HenryYT13/deskflow-app), selects the hardware-matched .bin, verifies chip_id/partition/SHA-256."""
        spec, detection_source = self.get_station_ota_target(requested_variant=variant)

        repo = "HenryYT13/deskflow-app"
        headers: Dict[str, str] = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "DeskFlow-OTA-Updater/4.0",
        }
        gh_tok = self._get_github_token()
        if gh_tok:
            headers["Authorization"] = f"Bearer {gh_tok}"

        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            rel_resp = await client.get(f"https://api.github.com/repos/{repo}/releases/latest", headers=headers)
            if rel_resp.status_code != 200:
                raise RuntimeError(f"github_release_check_failed_http_{rel_resp.status_code}")
            rel = rel_resp.json()

            def _try_pick_assets(release_obj: Dict[str, Any]):
                r_assets = release_obj.get("assets") or []
                b_asset, c_asset = ota_variants.select_release_asset(r_assets, spec)
                m_asset = ota_variants.select_release_manifest_asset(r_assets, spec)
                return b_asset, c_asset, m_asset

            bin_asset = None
            checksum_asset = None
            manifest_asset = None
            latest_err: Optional[Exception] = None
            try:
                bin_asset, checksum_asset, manifest_asset = _try_pick_assets(rel)
            except OtaCompatibilityError as exc:
                latest_err = exc

            # If /releases/latest lacks a variant-matched binary or signed manifest
            # (e.g., an unsigned branch release), scan recent stable releases for
            # the highest semver release with both a compatible .bin and .manifest.
            if bin_asset is None or manifest_asset is None:
                list_resp = await client.get(
                    f"https://api.github.com/repos/{repo}/releases?per_page=15",
                    headers=headers,
                )
                if list_resp.status_code == 200 and isinstance(list_resp.json(), list):
                    candidates = []
                    for cand in list_resp.json():
                        if cand.get("draft") or cand.get("prerelease"):
                            continue
                        try:
                            cb, cc, cm = _try_pick_assets(cand)
                        except OtaCompatibilityError:
                            continue
                        if cb is not None and cm is not None:
                            cver = str(cand.get("tag_name") or "").strip().lstrip("vV")
                            candidates.append((self._parse_semver(cver), cand, cb, cc, cm))
                    if candidates:
                        candidates.sort(key=lambda item: item[0], reverse=True)
                        _, rel, bin_asset, checksum_asset, manifest_asset = candidates[0]

            if bin_asset is None:
                if latest_err is not None:
                    raise latest_err
                raise FileNotFoundError("no_app_bin_asset_in_latest_release")

        tag = str(rel.get("tag_name") or "").strip()
        latest_ver = tag.lstrip("vV") or "0.0.0"
        release_url = str(rel.get("html_url") or "")
        release_notes = str(rel.get("body") or "").strip()[:4000]
        asset_name = str(bin_asset.get("name") or "")
        if not asset_name or not (bin_asset.get("url") or bin_asset.get("browser_download_url")):
            raise FileNotFoundError("no_app_bin_asset_in_latest_release")

        snap = self.get_station_snapshot()
        esp_ver = str(snap.get("fw_version") or self._ota_status.get("station_fw_version") or "0.0.0")
        server_ver = str(self._ota_status.get("version") or "0.0.0")

        cached_compatible = False
        if self.get_ota_firmware_path():
            try:
                self.validate_cached_ota_firmware(requested_variant=spec.variant)
                cached_compatible = (self._ota_status.get("filename") == asset_name)
            except (OtaCompatibilityError, FileNotFoundError):
                cached_compatible = False

        update_available = self._parse_semver(latest_ver) > self._parse_semver(esp_ver)
        server_needs_pull = (
            force
            or not self.get_ota_firmware_path()
            or not cached_compatible
            or self._parse_semver(latest_ver) > self._parse_semver(server_ver)
        )

        pulled = False
        if auto_pull and (server_needs_pull or update_available):
            async with httpx.AsyncClient(timeout=60.0, follow_redirects=False) as client:
                expected_sha256: Optional[str] = None
                sha_source = "computed_on_download"
                if checksum_asset is not None:
                    sums_raw = await self._download_github_asset(client, checksum_asset, gh_tok)
                    sums_map = ota_variants.parse_sha256sums(sums_raw.decode("utf-8", errors="replace"))
                    expected_sha256 = sums_map.get(asset_name.lower())
                    if expected_sha256:
                        sha_source = "release_SHA256SUMS.txt"
                    else:
                        raise OtaCompatibilityError(
                            "sha256_missing_in_checksums",
                            f"Release SHA256SUMS.txt does not contain a checksum entry for '{asset_name}'.",
                            {"asset_name": asset_name},
                        )

                fw_bytes = await self._download_github_asset(client, bin_asset, gh_tok)
                manifest_bytes: Optional[bytes] = None
                if manifest_asset is not None:
                    manifest_bytes = await self._download_github_asset(client, manifest_asset, gh_tok)

            saved_meta = await asyncio.to_thread(
                self.save_ota_firmware,
                fw_bytes,
                latest_ver,
                asset_name,
                spec.variant,
                expected_sha256,
                sha_source,
            )
            if manifest_bytes is not None:
                await asyncio.to_thread(
                    self.save_ota_manifest,
                    manifest_bytes,
                    spec,
                    saved_meta["sha256"],
                    saved_meta["size_bytes"],
                )
            else:
                self._ota_status["has_signed_manifest"] = False
                old_manifest = os.path.join(self._ota_dir, "manifest_latest.txt")
                if os.path.exists(old_manifest):
                    os.unlink(old_manifest)
            pulled = True

        self._ota_status["latest_version"] = latest_ver
        self._ota_status["release_url"] = release_url
        self._ota_status["release_notes"] = release_notes
        self._ota_status["checked_at"] = int(time.time())

        flashed = False
        flash_res: Optional[Dict[str, Any]] = None
        if auto_flash and (update_available or force) and self.get_ota_firmware_path(requested_variant=spec.variant):
            flash_res = self.trigger_ota_flash(public_base_url=public_base_url, variant=spec.variant)
            flashed = bool(flash_res.get("success"))

        return {
            "success": True,
            "current_esp_version": esp_ver,
            "server_version": self._ota_status.get("version"),
            "latest_version": latest_ver,
            "tag_name": tag,
            "release_url": release_url,
            "release_notes": release_notes,
            "asset_name": asset_name,
            "firmware_variant": spec.variant,
            "target_mcu": spec.target_mcu,
            "chip_id": spec.chip_id,
            "partition_layout": spec.partition_layout,
            "detection_source": detection_source,
            "sha256": self._ota_status.get("sha256"),
            "sha256_verified": bool(self._ota_status.get("sha256_verified")),
            "has_signed_manifest": bool(self._ota_status.get("has_signed_manifest")),
            "size_bytes": self._ota_status.get("size_bytes", 0),
            "update_available": update_available,
            "pulled": pulled,
            "flashed": flashed,
            "flash": flash_res,
        }

    # --- Phone & Cross-Device Notification Feed + ntfy Push ---
    def push_notification(self, kind: str, title: str, body: str, priority: str = "default") -> Dict[str, Any]:
        ev = {
            "id": str(uuid.uuid4()),
            "kind": kind,
            "title": title,
            "body": body,
            "priority": priority,
            "timestamp": time.time(),
        }
        with self._config_lock:
            self.notifications.append(ev)
            if len(self.notifications) > 60:
                self.notifications = self.notifications[-60:]
            ntfy_topic = str(self.device_settings.get("ntfy_topic") or "").strip()

        if ntfy_topic:
            threading.Thread(
                target=self._send_ntfy_sync,
                args=(ntfy_topic, title, body, priority),
                daemon=True,
            ).start()
        self.broadcast_sse_event("notification", ev)
        # (#67) Forward concise alert ticker to ESP32 main screen
        try:
            clean_ticker = unicodedata.normalize("NFD", f"{title}: {body}".replace("đ", "d").replace("Đ", "D"))
            clean_ticker = "".join(c for c in clean_ticker if unicodedata.category(c) != "Mn")[:96]
            self.mqtt_publish("deskflow/display", json.dumps({"action": "notif_ticker", "text": clean_ticker}), qos=0)
        except Exception:
            pass
        return ev

    @staticmethod
    def _send_ntfy_sync(topic: str, title: str, body: str, priority: str = "default") -> None:
        try:
            url = topic if topic.startswith("http") else f"https://ntfy.sh/{topic.lstrip('/')}"
            prio_map = {"urgent": "urgent", "high": "high", "default": "default"}
            headers = {
                "Title": title.encode("ascii", "ignore").decode("ascii") or "DeskFlow Alert",
                "Priority": prio_map.get(priority, "default"),
                "Tags": "DeskFlow,bell",
            }
            with httpx.Client(timeout=5.0) as client:
                client.post(url, content=body.encode("utf-8"), headers=headers)
        except Exception as e:
            logger.debug(f"[Notify] ntfy dispatch failed: {e}")

    def get_notifications(self, since: float = 0.0) -> List[Dict[str, Any]]:
        with self._config_lock:
            return [n for n in self.notifications if float(n.get("timestamp", 0)) > since]

    # --- #71 Real-time SSE Event Broadcast ---
    def register_sse_queue(self, q: Any) -> None:
        with self._config_lock:
            if q not in self._sse_queues:
                self._sse_queues.append(q)

    def unregister_sse_queue(self, q: Any) -> None:
        with self._config_lock:
            if q in self._sse_queues:
                self._sse_queues.remove(q)

    def broadcast_sse_event(self, event_type: str, data: Any) -> None:
        with self._config_lock:
            queues = list(self._sse_queues)
        if not queues:
            return
        payload = {"event": event_type, "data": data, "ts": int(time.time())}
        for q in queues:
            try:
                loop = getattr(q, "_deskflow_loop", None)
                if loop and not loop.is_closed():
                    loop.call_soon_threadsafe(self._safe_queue_put, q, payload)
                else:
                    self._safe_queue_put(q, payload)
            except Exception:
                pass

    @staticmethod
    def _safe_queue_put(q: Any, item: Any) -> None:
        try:
            if q.full():
                try:
                    q.get_nowait()
                except Exception:
                    pass
            q.put_nowait(item)
        except Exception:
            pass

    # --- #54 Dynamic Spotify BPM Sync ---
    def set_bpm_sync(self, enabled: bool) -> Dict[str, Any]:
        with self._config_lock:
            self.device_settings["bpm_sync_enabled"] = bool(enabled)
            self._save_settings()
        return {"success": True, "bpm_sync_enabled": bool(enabled)}

    # --- #28 Custom Boot Logo / Bitmap ---
    def set_boot_logo(self, title: str = "DESKFLOW", sub: str = "STATION", bitmap: str = "") -> Dict[str, Any]:
        clean_title = str(title or "DESKFLOW").strip()[:16]
        clean_sub = str(sub or "").strip()[:20]
        clean_bmp = re.sub(r"[^0-9a-fA-F]", "", str(bitmap or "")).upper()
        if clean_bmp and len(clean_bmp) not in (64, 256):
            raise ValueError("bitmap hex must be 64 chars (16x16) or 256 chars (32x32)")
        logo_cfg = {"title": clean_title, "sub": clean_sub, "bitmap": clean_bmp}
        with self._config_lock:
            self.device_settings["boot_logo"] = logo_cfg
            self._save_settings()
        payload = {"action": "boot_logo", **logo_cfg}
        ok = self.mqtt_publish("deskflow/display", json.dumps(payload, ensure_ascii=False))
        return {"success": ok, "boot_logo": logo_cfg}

    # --- #23 & #58-#63 Mini-Game Mode Selector (0..8) ---
    def set_game_mode(self, mode: int) -> Dict[str, Any]:
        mode_int = max(0, min(8, int(mode)))
        mode_names = {
            0: "Dino Runner",
            1: "Flappy Bird",
            2: "Snake",
            3: "2048 Mini",
            4: "Tetris Mini",
            5: "Space Invaders",
            6: "Ping Pong AI",
            7: "Reaction Tester",
            8: "Lucky Toolbox",
        }
        with self._config_lock:
            self.device_settings["active_mini_game"] = mode_int
            self._save_settings()
        payload = {"action": "game_mode", "mode": mode_int}
        ok = self.mqtt_publish("deskflow/display", json.dumps(payload))
        return {"success": ok, "mode": mode_int, "name": mode_names[mode_int]}

    # --- #75 ESP32 Screenshot Capture & Relay ---
    def request_screenshot(self) -> Dict[str, Any]:
        ok = self.mqtt_publish("deskflow/display", json.dumps({"action": "take_screenshot"}))
        return {"success": ok, "requested_at": int(time.time())}

    def save_screenshot_rgb565_rle(self, width: int, height: int, rle_bytes: bytes) -> Dict[str, Any]:
        """Decodes simple RGB565 RLE [count_u8, hi_u8, lo_u8]... or raw RGB565 into 24-bit BMP."""
        import struct
        w = max(1, min(320, int(width)))
        h = max(1, min(320, int(height)))
        total_px = w * h
        pixels_565: List[int] = []
        if len(rle_bytes) == total_px * 2:
            for i in range(0, len(rle_bytes), 2):
                pixels_565.append((rle_bytes[i] << 8) | rle_bytes[i + 1])
        else:
            idx = 0
            n = len(rle_bytes)
            while idx + 2 < n and len(pixels_565) < total_px:
                cnt = rle_bytes[idx]
                px = (rle_bytes[idx + 1] << 8) | rle_bytes[idx + 2]
                pixels_565.extend([px] * min(cnt, total_px - len(pixels_565)))
                idx += 3
        while len(pixels_565) < total_px:
            pixels_565.append(0)

        rgb_array = bytearray(w * h * 3)
        for y in range(h):
            dst_row = y * w * 3
            src_row = y * w
            for x in range(w):
                c = pixels_565[src_row + x]
                r8 = ((c >> 11) & 0x1F) * 255 // 31
                g8 = ((c >> 5) & 0x3F) * 255 // 63
                b8 = (c & 0x1F) * 255 // 31
                off = dst_row + x * 3
                rgb_array[off] = r8
                rgb_array[off + 1] = g8
                rgb_array[off + 2] = b8

        from PIL import Image
        out_path = os.path.join(self._data_dir, "latest_screenshot.png")
        os.makedirs(self._data_dir, exist_ok=True)
        img = Image.frombytes("RGB", (w, h), bytes(rgb_array))
        img.save(out_path, format="PNG", optimize=True)
        with self._config_lock:
            self.device_settings["last_screenshot_at"] = int(time.time())
            self._save_settings()
        return {"success": True, "size_bytes": len(bmp_bytes), "width": w, "height": h}

    def get_latest_screenshot_bytes(self) -> Optional[bytes]:
        out_path = os.path.join(self._data_dir, "latest_screenshot.png")
        if os.path.exists(out_path):
            with open(out_path, "rb") as f:
                return f.read()
        legacy_bmp = os.path.join(self._data_dir, "latest_screenshot.bmp")
        if os.path.exists(legacy_bmp):
            from PIL import Image
            import io
            buf = io.BytesIO()
            Image.open(legacy_bmp).save(buf, format="PNG")
            return buf.getvalue()
        return None

    # --- #57 GitHub Contributions & CI Status Sync ---
    async def sync_github_stats(self, username: Optional[str] = None) -> Dict[str, Any]:
        user = str(username or self.device_settings.get("github_username") or "HenryYT13").strip() or "HenryYT13"
        repos = 0
        followers = 0
        latest_repo = "deskflow-app"
        ci_status = "PASS"
        async with httpx.AsyncClient(timeout=8.0) as client:
            try:
                ur = await client.get(f"https://api.github.com/users/{user}", headers={"Accept": "application/vnd.github+json"})
                if ur.status_code == 200:
                    uj = ur.json()
                    repos = int(uj.get("public_repos") or 0)
                    followers = int(uj.get("followers") or 0)
                rr = await client.get(
                    f"https://api.github.com/users/{user}/repos?sort=updated&per_page=1",
                    headers={"Accept": "application/vnd.github+json"},
                )
                if rr.status_code == 200 and rr.json():
                    top = rr.json()[0]
                    latest_repo = str(top.get("name") or latest_repo)
                    wr = await client.get(
                        f"https://api.github.com/repos/{user}/{latest_repo}/actions/runs?per_page=1",
                        headers={"Accept": "application/vnd.github+json"},
                    )
                    if wr.status_code == 200:
                        runs = wr.json().get("workflow_runs") or []
                        if runs:
                            conc = str(runs[0].get("conclusion") or runs[0].get("status") or "success").upper()
                            ci_status = "PASS" if conc == "SUCCESS" else ("RUN" if conc == "IN_PROGRESS" else "FAIL")
            except Exception as e:
                logger.warning(f"[GitHub Stats] Fetch fallback: {e}")

        info = {
            "username": user,
            "repos": repos,
            "followers": followers,
            "latest_repo": latest_repo,
            "ci_status": ci_status,
            "updated_at": int(time.time()),
        }
        with self._config_lock:
            self.device_settings["github_username"] = user
            self.device_settings["github_stats"] = info
            self._save_settings()
        self.mqtt_publish("deskflow/display", json.dumps({"action": "github_stats", **info}, ensure_ascii=False))
        return {"success": True, **info}

    # --- #157 GitHub / Vercel Webhook Flash & Alert ---
    def record_webhook_event(self, provider: str, target: str, status: str, summary: str) -> Dict[str, Any]:
        is_fail = any(k in status.lower() for k in ("fail", "error", "cancel"))
        ev = {
            "provider": provider,
            "target": target,
            "status": status,
            "summary": summary,
            "failed": is_fail,
            "timestamp": int(time.time()),
        }
        with self._config_lock:
            self.device_settings["last_webhook_event"] = ev
            self._save_settings()
        self.push_notification(
            f"webhook_{provider}",
            f"{provider.upper()} {target}: {status}",
            summary,
            "urgent" if is_fail else "high",
        )
        # Flash green or red on the 24-LED ring
        self.mqtt_publish("deskflow/display", json.dumps({
            "action": "webhook_flash",
            "color": "#EF4444" if is_fail else "#22C55E",
            "summary": summary[:42],
        }))
        return {"success": True, "event": ev}

    # --- #42 Saved Custom Melody Library ---
    def _load_melody_library(self) -> List[Dict[str, Any]]:
        try:
            if os.path.exists(self._melody_library_file):
                with open(self._melody_library_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        return data
        except Exception as e:
            logger.warning(f"[MelodyLib] Load failed: {e}")
        return []

    def _save_melody_library(self) -> None:
        os.makedirs(self._data_dir, exist_ok=True)
        tmp = f"{self._melody_library_file}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._melody_library, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self._melody_library_file)

    def list_saved_melodies(self) -> List[Dict[str, Any]]:
        with self._config_lock:
            return [dict(m) for m in self._melody_library]

    def save_custom_melody(self, name: str, notes: List[List[int]], source: str = "custom") -> Dict[str, Any]:
        clean_name = str(name or "My Melody").strip()[:48] or "My Melody"
        sanitized: List[List[int]] = []
        for item in notes or []:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            freq = max(0, min(8000, int(item[0])))
            dur = max(30, min(4000, int(item[1])))
            sanitized.append([freq, dur])
        if not sanitized:
            raise ValueError("melody must contain at least one [freq, duration_ms] note")
        entry = {
            "id": uuid.uuid4().hex[:10],
            "name": clean_name,
            "source": str(source or "custom"),
            "note_count": len(sanitized),
            "duration_ms": sum(n[1] for n in sanitized),
            "notes": sanitized[:480],
            "created_at": int(time.time()),
        }
        with self._config_lock:
            self._melody_library.insert(0, entry)
            self._melody_library = self._melody_library[:50]
            self._save_melody_library()
        return entry

    def delete_saved_melody(self, melody_id: str) -> bool:
        with self._config_lock:
            before = len(self._melody_library)
            self._melody_library = [m for m in self._melody_library if m.get("id") != melody_id]
            if len(self._melody_library) != before:
                self._save_melody_library()
                return True
            return False

    async def play_saved_melody(self, melody_id: str) -> Dict[str, Any]:
        target = None
        with self._config_lock:
            for m in self._melody_library:
                if m.get("id") == melody_id:
                    target = dict(m)
                    break
        if not target:
            raise FileNotFoundError("saved_melody_not_found")
        return await self.play_melody(notes=target["notes"], title=target["name"])

    # --- #45 Voice TTS Morning Briefing Data ---
    def build_morning_briefing(self) -> Dict[str, Any]:
        from timetable import get_dual_day_tkb
        from calendar_service import calendar_service

        vn_now = datetime.now(timezone(timedelta(hours=7)))
        snap = self.get_station_snapshot()
        weather_text = str(snap.get("weather") or self.device_status.get("weather") or "chưa có dữ liệu")
        tkb = get_dual_day_tkb() or {}
        today_tkb = tkb.get("today") or {}
        subjects = today_tkb.get("subjects") or []
        uniform = today_tkb.get("uniform") or ""

        cal_status = calendar_service.get_public_status() or {}
        today_events = [e for e in (cal_status.get("events") or []) if e.get("is_today")]

        with self._config_lock:
            countdowns = sorted(
                [c for c in self.countdowns if not c.get("is_expired")],
                key=lambda x: x.get("target_date", "9999"),
            )
            notes = list(self.notes)

        subj_txt = ", ".join(subjects[:6]) if subjects else "không có tiết học nào"
        ev_txt = ", ".join(
            f"{e.get('start_time', '')} {e.get('title', '')}".strip() for e in today_events[:4]
        ) or "không có lịch hẹn Google Calendar"

        parts = [
            f"Chào buổi sáng! Hôm nay là {vn_now.strftime('%d tháng %m năm %Y')}.",
            f"Thời tiết tại {self.device_settings.get('weather_city', 'Ha Long')} hiện đang là {weather_text}.",
            f"Thời khóa biểu hôm nay: {subj_txt}.",
        ]
        if uniform:
            parts.append(f"Đồng phục: {uniform}.")
        parts.append(f"Lịch hẹn trong ngày: {ev_txt}.")
        if countdowns:
            top_cd = countdowns[0]
            try:
                tgt = date.fromisoformat(str(top_cd.get("target_date")))
                days_left = (tgt - vn_now.date()).days
                parts.append(f"Đếm ngược gần nhất: {top_cd.get('title')} còn {days_left} ngày.")
            except Exception:
                pass
        if notes:
            parts.append(f"Bạn đang có {len(notes)} ghi chú trên bàn làm việc.")
        parts.append("Chúc bạn một ngày học tập và làm việc thật hiệu quả cùng DeskFlow!")

        return {
            "tts_text": " ".join(parts),
            "date": vn_now.strftime("%Y-%m-%d"),
            "weather": weather_text,
            "subjects": subjects,
            "uniform": uniform,
            "events": today_events[:5],
            "notes_count": len(notes),
        }

    # --- #80 1-Click Backup & Restore JSON ---
    def export_backup(self) -> Dict[str, Any]:
        from calendar_service import calendar_service
        with self._config_lock:
            return {
                "backup_version": "2.2.0",
                "exported_at": int(time.time()),
                "device_settings": dict(self.device_settings),
                "clock_config": dict(self.clock_config),
                "notes": list(self.notes),
                "active_note_id": self.active_note_id,
                "countdowns": list(self.countdowns),
                "active_countdown_id": self.active_countdown_id,
                "alarms": list(self.alarms),
                "melody_library": list(self._melody_library),
                "calendar_config": dict(calendar_service.config),
            }

    def restore_backup(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("invalid_backup_payload")
        from calendar_service import calendar_service

        restored_sections: List[str] = []
        with self._config_lock:
            if isinstance(payload.get("device_settings"), dict):
                self.device_settings.update(payload["device_settings"])
                restored_sections.append("device_settings")
            if isinstance(payload.get("clock_config"), dict):
                self.clock_config.update(payload["clock_config"])
                restored_sections.append("clock_config")
            if isinstance(payload.get("notes"), list):
                self.notes = payload["notes"]
                self.active_note_id = payload.get("active_note_id")
                restored_sections.append("notes")
            if isinstance(payload.get("countdowns"), list):
                self.countdowns = payload["countdowns"]
                self.active_countdown_id = payload.get("active_countdown_id")
                restored_sections.append("countdowns")
            if isinstance(payload.get("alarms"), list):
                self.alarms = payload["alarms"]
                restored_sections.append("alarms")
            if isinstance(payload.get("melody_library"), list):
                self._melody_library = payload["melody_library"][:50]
                self._save_melody_library()
                restored_sections.append("melody_library")
            self._save_settings()

        if isinstance(payload.get("calendar_config"), dict):
            cfg = payload["calendar_config"]
            calendar_service.update_config(
                ics_url=cfg.get("ics_url"),
                enabled=cfg.get("enabled"),
                selected_calendar_id=cfg.get("selected_calendar_id"),
                selected_calendar_ids=cfg.get("selected_calendar_ids"),
                sync_days=cfg.get("sync_days"),
            )
            restored_sections.append("calendar_config")

        try:
            self.publish_hardware_settings(force=True)
            self.sync_notes_to_station()
            self.sync_countdowns_to_station()
        except Exception:
            pass
        return {"success": True, "restored": restored_sections}


# Global singleton instance
station_control = StationControlManager()
