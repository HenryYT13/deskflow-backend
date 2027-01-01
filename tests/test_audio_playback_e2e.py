import base64
import json
import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import paho.mqtt.client as mqtt
from aiohttp.test_utils import AioHTTPTestCase
from aiohttp import web

from alarm_engine import AlarmEngine, alarm_engine
from midi_parser import get_preset, get_preset_list, inspect_midi_tracks, parse_midi_bytes
from station_control import StationControlManager, station_control
from focus_mode.auth import FocusAuth
from focus_mode.storage import FocusStorage
from focus_mode.app_routes import register_app_routes


def _build_original_smf_format1() -> bytes:
    """
    Constructs a synthetic, original 2-track Standard MIDI File (Format 1, 480 tpq, 120 BPM):
    - Track 0 (Bass): C3 -> G2 (low accompaniment)
    - Track 1 (Lead): C4 -> E4 -> G4 -> C5 original arpeggio jingle
    Contains zero copyrighted musical content.
    """
    header = b"MThd" + (6).to_bytes(4, "big") + (1).to_bytes(2, "big") + (2).to_bytes(2, "big") + (480).to_bytes(2, "big")

    def _trk(events: bytes) -> bytes:
        body = events + b"\x00\xFF\x2F\x00"
        return b"MTrk" + len(body).to_bytes(4, "big") + body

    # Track 0: tempo 120 BPM (500000 us/q), name "Bass", low bass notes (C3=48, G2=43)
    t0 = (
        b"\x00\xFF\x51\x03\x07\xA1\x20"
        b"\x00\xFF\x03\x04Bass"
        b"\x00\x90\x30\x50\x83\x60\x80\x30\x00"
        b"\x00\x90\x2B\x50\x83\x60\x80\x2B\x00"
    )
    # Track 1: name "Original Lead", 8 arpeggio notes in C major (C5-E5-G5-C6 x2)
    notes = [72, 76, 79, 84, 79, 76, 72, 76]
    t1_parts = [b"\x00\xFF\x03\x0DOriginal Lead"]
    for n in notes:
        t1_parts.append(bytes([0x00, 0x91, n, 0x60, 0x81, 0x70, 0x81, n, 0x00]))
    t1 = b"".join(t1_parts)

    return header + _trk(t0) + _trk(t1)


class _MockMqttClient:
    def __init__(self, connected: bool = True):
        self._connected = connected
        self.published = []

    def is_connected(self) -> bool:
        return self._connected

    def publish(self, topic: str, payload: str, qos: int = 0):
        self.published.append({"topic": topic, "payload": payload, "qos": qos})
        return SimpleNamespace(rc=mqtt.MQTT_ERR_SUCCESS)


class AudioPipelineUnitTests(unittest.TestCase):
    def test_original_smf_inspect_and_parse(self):
        midi_bytes = _build_original_smf_format1()
        info = inspect_midi_tracks(midi_bytes)
        self.assertEqual(info["format"], 1)
        self.assertEqual(info["track_count"], 2)
        self.assertEqual(info["suggested_lead"], 1)
        self.assertEqual(info["tracks"][1]["name"], "Original Lead")
        self.assertEqual(info["tracks"][1]["note_count"], 8)

        lead_notes = parse_midi_bytes(midi_bytes, selected_tracks=[1])
        self.assertGreaterEqual(len(lead_notes), 8)
        self.assertTrue(all(len(pair) == 2 and pair[1] >= 20 for pair in lead_notes))
        # Public-domain preset must be present
        pd_preset = get_preset("ode_to_joy")
        self.assertIsNotNone(pd_preset)
        self.assertGreater(len(pd_preset["notes"]), 5)
        self.assertTrue(any(p["id"] == "ode_to_joy" for p in get_preset_list()))

    def test_station_online_standby_accuracy(self):
        mgr = StationControlManager()
        mgr.device_status = {"wifi_rssi": -55, "battery_pct": 0, "last_seen": 0}
        self.assertFalse(mgr.is_station_online())
        st_off = mgr.get_status()
        self.assertFalse(st_off["esp_connected"])
        self.assertFalse(st_off["station"]["online"])
        self.assertFalse(st_off["station"]["connected"])

        # Stale heartbeat (120s ago) must report standby/offline
        mgr.device_status["last_seen"] = time.time() - 120.0
        self.assertFalse(mgr.is_station_online())
        self.assertFalse(mgr.get_status()["station"]["online"])

        # Fresh heartbeat reports Online + audio/speaker metadata + virtual battery display
        mgr.device_status.update({
            "last_seen": time.time(),
            "wifi_rssi": -52,
            "battery_pct": 0,
            "display_battery_pct": 100,
            "virtual_battery": True,
            "external_speaker": True,
            "airplay": True,
            "buzzer_enabled": True,
            "audio_muted": False,
            "audio_source": "system_tone",
        })
        self.assertTrue(mgr.is_station_online())
        st_on = mgr.get_status()
        self.assertTrue(st_on["esp_connected"])
        self.assertTrue(st_on["station"]["online"])
        self.assertTrue(st_on["station"]["connected"])
        self.assertTrue(st_on["station"]["external_speaker"])
        self.assertEqual(st_on["station"]["battery_pct"], 0)
        self.assertEqual(st_on["station"]["display_battery_pct"], 100)

    def test_audio_ack_tracking(self):
        mgr = StationControlManager()
        mgr.device_status["last_seen"] = time.time()
        mgr.on_audio_ack({
            "action": "audio_ack",
            "command": "melody_play",
            "ok": True,
            "source": "melody",
            "detail": "Ode to Joy",
            "external_speaker": True,
            "buzzer_enabled": True,
            "audio_muted": False,
            "active_source": "system_tone",
        })
        audio_st = mgr.get_audio_status()
        self.assertTrue(audio_st["station_online"])
        self.assertTrue(audio_st["buzzer_enabled"])
        self.assertEqual(audio_st["last_audio_ack"]["command"], "melody_play")
        self.assertTrue(audio_st["last_audio_ack"]["ok"])
        self.assertEqual(audio_st["last_audio_ack"]["detail"], "Ode to Joy")


class AudioRoutesEndToEndTest(AioHTTPTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._mock_mqtt = _MockMqttClient(connected=True)
        self._orig_alarm_mqtt = alarm_engine.mqtt_client
        self._orig_station_mqtt = station_control._mqtt_client
        self._orig_lib_file = station_control._melody_library_file
        self._orig_lib = list(station_control._melody_library)
        self._orig_dev_status = dict(station_control.device_status)

        alarm_engine.set_mqtt_client(self._mock_mqtt)
        station_control.set_mqtt_client(self._mock_mqtt)
        station_control._melody_library_file = os.path.join(self._tmp.name, "melody_library.json")
        station_control._melody_library = []
        station_control.device_status.update({
            "last_seen": time.time(),
            "wifi_rssi": -50,
            "battery_pct": 80,
            "display_battery_pct": 100,
            "virtual_battery": True,
            "external_speaker": True,
            "airplay": True,
            "buzzer_enabled": True,
            "audio_muted": False,
        })

        self.storage = FocusStorage(data_dir=self._tmp.name)
        self.storage.initialize()
        self.auth = FocusAuth(storage=self.storage)
        code, _ = await self.auth.generate_pairing_code(scopes=["control", "focus", "read"])
        pair_info = await self.auth.consume_pairing_code(
            code=code,
            device_name="AudioTestClient",
            platform="test",
            client_ip="127.0.0.1",
        )
        self.token = pair_info["device_token"]
        self.headers = {"Authorization": f"Bearer {self.token}"}

        app = web.Application()
        register_app_routes(app, self.auth)
        return app

    async def tearDownAsync(self):
        alarm_engine.set_mqtt_client(self._orig_alarm_mqtt)
        station_control.set_mqtt_client(self._orig_station_mqtt)
        station_control._melody_library_file = self._orig_lib_file
        station_control._melody_library = self._orig_lib
        station_control.device_status.clear()
        station_control.device_status.update(self._orig_dev_status)
        self.storage.release_process_lock()
        self._tmp.cleanup()
        await super().tearDownAsync()

    async def test_full_audio_dashboard_pipeline(self):
        # 1. Public-domain melody preset playback
        resp = await self.client.post(
            "/api/app/control/melody/play",
            headers=self.headers,
            json={"preset_id": "ode_to_joy"},
        )
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertTrue(body["success"])
        self.assertTrue(body["station_online"])
        self.assertGreater(body["note_count"], 5)
        last_msg = self._mock_mqtt.published[-1]
        self.assertEqual(last_msg["topic"], "deskflow/alarm")
        self.assertEqual(last_msg["qos"], 1)
        payload = json.loads(last_msg["payload"])
        self.assertEqual(payload["action"], "melody_play")
        self.assertEqual(payload["title"], "Ode to Joy")
        # Compact JSON check (no extra whitespace)
        self.assertNotIn(": ", last_msg["payload"])

        # 2. Multi-track original MIDI inspect + track-selected playback
        midi_bytes = _build_original_smf_format1()
        ins_resp = await self.client.post(
            "/api/app/control/melody/inspect",
            headers={**self.headers, "X-Filename": "original_arpeggio.mid"},
            data=midi_bytes,
        )
        self.assertEqual(ins_resp.status, 200)
        ins_data = await ins_resp.json()
        self.assertEqual(ins_data["track_count"], 2)
        self.assertEqual(ins_data["suggested_lead"], 1)

        midi_b64 = base64.b64encode(midi_bytes).decode("ascii")
        midi_resp = await self.client.post(
            "/api/app/control/melody/play",
            headers=self.headers,
            json={
                "midi_base64": midi_b64,
                "filename": "original_arpeggio.mid",
                "title": "Original Arpeggio",
                "selected_tracks": [1],
            },
        )
        self.assertEqual(midi_resp.status, 200)
        midi_body = await midi_resp.json()
        self.assertTrue(midi_body["success"])
        self.assertGreaterEqual(midi_body["note_count"], 8)

        # 3. Mini-Piano notes + Saved Melody Library CRUD + Play
        piano_notes = [[262, 180], [330, 180], [392, 180], [523, 240]]
        piano_resp = await self.client.post(
            "/api/app/control/melody/play",
            headers=self.headers,
            json={"title": "Original Piano Chime", "notes": piano_notes},
        )
        self.assertEqual(piano_resp.status, 200)

        save_resp = await self.client.post(
            "/api/app/control/melody/library",
            headers=self.headers,
            json={"name": "Original Piano Chime", "notes": piano_notes, "source": "piano"},
        )
        self.assertEqual(save_resp.status, 200)
        saved_id = (await save_resp.json())["item"]["id"]

        play_saved_resp = await self.client.post(
            f"/api/app/control/melody/library/{saved_id}/play",
            headers=self.headers,
        )
        self.assertEqual(play_saved_resp.status, 200)

        # 4. Morse Studio play & stop
        morse_resp = await self.client.post(
            "/api/app/control/morse/play",
            headers=self.headers,
            json={"pattern": "... --- ...", "unit_ms": 80, "freq": 1200},
        )
        self.assertEqual(morse_resp.status, 200)
        self.assertEqual(json.loads(self._mock_mqtt.published[-1]["payload"])["action"], "morse_play")

        morse_stop = await self.client.post("/api/app/control/morse/stop", headers=self.headers)
        self.assertEqual(morse_stop.status, 200)
        self.assertEqual(json.loads(self._mock_mqtt.published[-1]["payload"])["action"], "morse_stop")

        # 5. Test Buzz, Melody Stop, Emergency Stop
        buzz_resp = await self.client.post("/api/app/control/alarm/buzz", headers=self.headers, json={"duration": 250})
        self.assertEqual(buzz_resp.status, 200)
        self.assertEqual(json.loads(self._mock_mqtt.published[-1]["payload"])["action"], "buzz")

        stop_mel = await self.client.post("/api/app/control/melody/stop", headers=self.headers)
        self.assertEqual(stop_mel.status, 200)
        self.assertEqual(json.loads(self._mock_mqtt.published[-1]["payload"])["action"], "melody_stop")

        estop = await self.client.post("/api/app/control/alarm/emergency-stop", headers=self.headers)
        self.assertEqual(estop.status, 200)
        estop_payload = json.loads(self._mock_mqtt.published[-1]["payload"])
        self.assertEqual(estop_payload["action"], "stop_alarm")
        self.assertTrue(estop_payload["emergency"])
        self.assertTrue(estop_payload["stop_all_audio"])

        # 6. Audio status endpoint reflects online, speaker mode & ack state
        station_control.on_audio_ack({"command": "stop_alarm", "ok": True, "source": "none", "detail": "emergency_stop", "external_speaker": True})
        ast = await self.client.get("/api/app/control/audio/status", headers=self.headers)
        self.assertEqual(ast.status, 200)
        ast_data = await ast.json()
        self.assertTrue(ast_data["station_online"])
        self.assertEqual(ast_data["audio_output_mode"], "speaker_i2s")
        self.assertEqual(ast_data["playback_state"], "stopped")
        self.assertEqual(ast_data["last_audio_ack"]["command"], "stop_alarm")

        # 7. Test Alarm trigger + anti-oversleep solve flow
        t_alarm = await self.client.post("/api/app/control/alarm/test", headers=self.headers)
        self.assertEqual(t_alarm.status, 200)
        t_body = await t_alarm.json()
        self.assertTrue(t_body["success"])
        self.assertEqual(t_body["playback_state"], "playing")
        self.assertTrue(t_body["cmd_id"])
        self.assertEqual(json.loads(self._mock_mqtt.published[-1]["payload"])["action"], "math_alarm_trigger")
        # Emergency stop cleans up active test alarm
        estop2 = await self.client.post("/api/app/control/alarm/emergency-stop", headers=self.headers)
        self.assertEqual(estop2.status, 200)
        self.assertEqual((await estop2.json())["playback_state"], "stopped")

    async def test_audio_ack_correlation_and_failure_states(self):
        import asyncio

        # Correlated ACK success on play_melody
        async def _send_ack_later():
            await asyncio.sleep(0.05)
            last_p = json.loads(self._mock_mqtt.published[-1]["payload"])
            station_control.on_audio_ack({
                "cmd_id": last_p["cmd_id"],
                "command": "melody_play",
                "ok": True,
                "source": "melody",
                "detail": "Ode to Joy",
                "external_speaker": True,
                "buzzer_enabled": True,
                "audio_muted": False,
                "active_source": "system_tone",
            })

        task = asyncio.create_task(_send_ack_later())
        res = await station_control.play_melody(notes=[[440, 180]], title="Ode to Joy", wait_ack_timeout=1.0)
        await task
        self.assertTrue(res["acked"])
        self.assertTrue(res["ack_ok"])
        self.assertEqual(res["playback_state"], "playing")
        self.assertIsNone(res["error"])

        # Hardware-rejected ACK (muted) reports failed + exact error reason
        async def _send_muted_ack():
            await asyncio.sleep(0.05)
            last_p = json.loads(self._mock_mqtt.published[-1]["payload"])
            station_control.on_audio_ack({
                "cmd_id": last_p["cmd_id"],
                "command": "morse_play",
                "ok": False,
                "source": "morse",
                "detail": "audio_muted",
                "external_speaker": True,
                "buzzer_enabled": True,
                "audio_muted": True,
                "active_source": "none",
            })

        task2 = asyncio.create_task(_send_muted_ack())
        res2 = await station_control.play_morse(pattern="... --- ...", wait_ack_timeout=1.0)
        await task2
        self.assertTrue(res2["acked"])
        self.assertFalse(res2["ack_ok"])
        self.assertEqual(res2["playback_state"], "failed")
        self.assertEqual(res2["error"], "audio_muted")

        # Offline station reports failed + station_offline immediately
        station_control.device_status["last_seen"] = time.time() - 120.0
        off_resp = await self.client.post(
            "/api/app/control/melody/play",
            headers=self.headers,
            json={"title": "Offline Test", "notes": [[440, 180]]},
        )
        self.assertEqual(off_resp.status, 200)
        off_body = await off_resp.json()
        self.assertFalse(off_body["station_online"])
        self.assertEqual(off_body["playback_state"], "failed")
        self.assertEqual(off_body["error"], "station_offline")

        # Disconnected MQTT returns HTTP 503 with playback_state=failed
        self._mock_mqtt._connected = False
        err_resp = await self.client.post(
            "/api/app/control/morse/play",
            headers=self.headers,
            json={"pattern": "... --- ..."},
        )
        self.assertEqual(err_resp.status, 503)
        err_body = await err_resp.json()
        self.assertEqual(err_body["error"]["code"], "mqtt_publish_failed")
        self.assertEqual(err_body["error"]["playback_state"], "failed")


if __name__ == "__main__":
    unittest.main()
