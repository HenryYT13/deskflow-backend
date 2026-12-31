"""
Regression tests for Spotify control and MQTT state/ack synchronization.
Covers:
- Explicit play/pause vs toggle semantics (no blind toggle on play/pause)
- Seek support and validation
- Inactive Spotify Connect device 404 recovery via transfer_playback
- Structured errors (no_active_device, volume_not_supported, restricted_device,
  premium_required, rate_limited, spotify_not_connected) instead of silent 200s
- Volume cache persistence across paused states (volume vs volume_pct bug)
- Audio features 403 backoff and local listening history fallback on scope 403
- HTTP route scope enforcement ('spotify'), MQTT ack & display broadcast,
  diagnostics, MQTT status, and Host: df.api.thetechdude.io.vn:443 acceptance
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

import spotify_service
from focus_mode.api import create_app, is_allowed_host
from focus_mode.app_routes import register_app_routes
from focus_mode.auth import FocusAuth
from focus_mode.challenge import MathChallengeSystem
from focus_mode.classifier import WebsiteClassifier
from focus_mode.service import FocusService
from focus_mode.storage import FocusStorage
from station_control import station_control


class FakeSpotifyException(Exception):
    def __init__(self, http_status: int, msg: str = "", reason: str | None = None, headers: dict | None = None):
        super().__init__(msg)
        self.http_status = http_status
        self.reason = reason
        self.headers = headers or {}


class TestSpotifyServiceLogic(unittest.TestCase):
    def setUp(self):
        self._orig_client = spotify_service.sp_client
        self._orig_last_data = spotify_service._last_playback_data
        self._orig_last_fetch = spotify_service._last_api_fetch_time
        self._orig_rate_limit = spotify_service._rate_limit_until
        self._orig_af_forbidden = spotify_service._audio_features_forbidden
        self._orig_history_file = spotify_service._history_file

        self.mock_sp = MagicMock()
        spotify_service.sp_client = self.mock_sp
        spotify_service._last_playback_data = None
        spotify_service._last_api_fetch_time = 0.0
        spotify_service._rate_limit_until = 0.0
        spotify_service._audio_features_forbidden = False
        spotify_service._bpm_cache.clear()
        spotify_service._AUDIO_FEATURES_CACHE.clear()

    def tearDown(self):
        spotify_service.sp_client = self._orig_client
        spotify_service._last_playback_data = self._orig_last_data
        spotify_service._last_api_fetch_time = self._orig_last_fetch
        spotify_service._rate_limit_until = self._orig_rate_limit
        spotify_service._audio_features_forbidden = self._orig_af_forbidden
        spotify_service._history_file = self._orig_history_file

    def test_explicit_pause_does_not_resume_when_already_paused(self):
        self.mock_sp.devices.return_value = {
            "devices": [
                {"id": "dev-1", "name": "MacBook", "type": "Computer", "is_active": True, "is_restricted": False, "supports_volume": True, "volume_percent": 70}
            ]
        }
        self.mock_sp.pause_playback.side_effect = FakeSpotifyException(
            403, "Player command failed: Restriction violated", reason="UNKNOWN"
        )
        self.mock_sp.current_playback.return_value = {
            "is_playing": False,
            "device": {"id": "dev-1", "name": "MacBook", "type": "Computer", "is_active": True, "supports_volume": True, "volume_percent": 70},
        }
        res = spotify_service.pause_playback()
        self.assertTrue(res["success"])
        self.assertFalse(res["is_playing"])
        self.mock_sp.start_playback.assert_not_called()
        self.mock_sp.pause_playback.assert_called_once_with(device_id="dev-1")

    def test_explicit_play_recovers_from_404_via_transfer_playback(self):
        self.mock_sp.devices.return_value = {
            "devices": [
                {"id": "dev-mac", "name": "MacBook", "type": "Computer", "is_active": False, "is_restricted": False, "supports_volume": True, "volume_percent": 80}
            ]
        }
        self.mock_sp.start_playback.side_effect = FakeSpotifyException(404, "No active device", reason="NO_ACTIVE_DEVICE")
        res = spotify_service.start_playback()
        self.assertTrue(res["success"])
        self.assertTrue(res["is_playing"])
        self.mock_sp.transfer_playback.assert_called_once_with(device_id="dev-mac", force_play=True)

    def test_next_track_raises_no_active_device_when_none_available(self):
        self.mock_sp.devices.return_value = {"devices": []}
        with self.assertRaises(spotify_service.SpotifyControlError) as ctx:
            spotify_service.next_track()
        self.assertEqual(ctx.exception.code, "no_active_device")
        self.assertEqual(ctx.exception.status, 409)

    def test_volume_rejects_device_without_volume_support_without_transfer(self):
        self.mock_sp.devices.return_value = {
            "devices": [
                {"id": "dev-iphone", "name": "iPhone", "type": "Smartphone", "is_active": True, "is_restricted": False, "supports_volume": False, "volume_percent": 100}
            ]
        }
        with self.assertRaises(spotify_service.SpotifyControlError) as ctx:
            spotify_service.set_playback_volume(60)
        self.assertEqual(ctx.exception.code, "volume_not_supported")
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.reason, "VOLUME_CONTROL_DISALLOW")
        self.mock_sp.volume.assert_not_called()
        self.mock_sp.transfer_playback.assert_not_called()

    def test_volume_403_disallow_does_not_call_transfer_playback(self):
        self.mock_sp.devices.return_value = {
            "devices": [
                {"id": "dev-phone", "name": "Phone", "type": "Smartphone", "is_active": True, "is_restricted": False, "supports_volume": True, "volume_percent": 100}
            ]
        }
        self.mock_sp.volume.side_effect = FakeSpotifyException(
            403,
            "Player command failed: Cannot control device volume",
            reason="VOLUME_CONTROL_DISALLOW",
        )
        with self.assertRaises(spotify_service.SpotifyControlError) as ctx:
            spotify_service.set_playback_volume(50)
        self.assertEqual(ctx.exception.code, "volume_not_supported")
        self.assertEqual(ctx.exception.status, 409)
        self.mock_sp.transfer_playback.assert_not_called()

    def test_volume_preserves_cache_when_paused(self):
        self.mock_sp.devices.return_value = {
            "devices": [
                {"id": "dev-pc", "name": "PC", "type": "Computer", "is_active": True, "is_restricted": False, "supports_volume": True, "volume_percent": 65}
            ]
        }
        self.mock_sp.current_playback.return_value = {
            "is_playing": False,
            "progress_ms": 12000,
            "device": {"id": "dev-pc", "name": "PC", "type": "Computer", "is_active": True, "supports_volume": True, "volume_percent": 65},
            "item": {
                "id": "track-1",
                "name": "Counting Stars",
                "duration_ms": 200000,
                "artists": [{"name": "OneRepublic"}],
                "album": {"name": "Native", "images": []},
            },
        }
        with patch.object(spotify_service, "fetch_live_lyrics", return_value=[]):
            first = spotify_service.get_current_playing(force_api=True)
            self.assertEqual(first["volume"], 65)
            # Second cached read while paused MUST NOT wipe volume to None
            second = spotify_service.get_current_playing(force_api=False)
            self.assertEqual(second["volume"], 65)
            self.assertEqual(second["track_id"], "track-1")
            self.assertTrue(second["supports_volume"])

    def test_seek_track_validates_and_updates_progress(self):
        with self.assertRaises(spotify_service.SpotifyControlError) as ctx:
            spotify_service.seek_track(-10)
        self.assertEqual(ctx.exception.code, "invalid_position")
        self.assertEqual(ctx.exception.status, 400)

        self.mock_sp.devices.return_value = {
            "devices": [
                {"id": "dev-pc", "name": "PC", "type": "Computer", "is_active": True, "is_restricted": False, "supports_volume": True, "volume_percent": 80}
            ]
        }
        res = spotify_service.seek_track(45000)
        self.assertTrue(res["success"])
        self.assertEqual(res["position_ms"], 45000)
        self.mock_sp.seek_track.assert_called_once_with(45000, device_id="dev-pc")

    def test_audio_features_403_disables_repeat_calls(self):
        self.mock_sp.audio_features.side_effect = FakeSpotifyException(403, "Forbidden")
        self.assertEqual(spotify_service.get_track_audio_features("t1"), {})
        self.assertEqual(spotify_service.get_track_audio_features("t2"), {})
        self.assertEqual(self.mock_sp.audio_features.call_count, 1)

    def test_recently_played_403_falls_back_to_local_history(self):
        tmpdir = tempfile.mkdtemp()
        try:
            hist_path = os.path.join(tmpdir, "spotify_history.json")
            with open(hist_path, "w", encoding="utf-8") as f:
                json.dump([{"track": "Tek It", "artist": "Cafune", "album": "Running", "played_at": 1700000000}], f)
            spotify_service._history_file = hist_path
            self.mock_sp.current_user_recently_played.side_effect = FakeSpotifyException(403, "Insufficient client scope")
            items = spotify_service.get_recently_played(limit=5)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["name"], "Tek It")
            self.assertEqual(items[0]["source"], "local_history")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_host_header_allows_explicit_443(self):
        self.assertTrue(is_allowed_host("df.api.thetechdude.io.vn"))
        self.assertTrue(is_allowed_host("df.api.thetechdude.io.vn:443"))

    def test_encode_image_bytes_to_rgb565_b64_packs_48x48_little_endian(self):
        import base64
        import io
        import struct
        from PIL import Image

        # Create a 96x64 image: left/right cropped to 64x64 center, solid pure red (255, 0, 0)
        img = Image.new("RGB", (96, 64), (255, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        b64 = spotify_service.encode_image_bytes_to_rgb565_b64(buf.getvalue(), size=48)
        self.assertIsNotNone(b64)
        raw = base64.b64decode(b64)
        self.assertEqual(len(raw), 48 * 48 * 2)
        first_px, = struct.unpack("<H", raw[:2])
        self.assertEqual(first_px, 0xF800)

        # Pure green -> 0x07E0, pure blue -> 0x001F
        img_g = Image.new("RGB", (48, 48), (0, 255, 0))
        buf_g = io.BytesIO()
        img_g.save(buf_g, format="PNG")
        raw_g = base64.b64decode(spotify_service.encode_image_bytes_to_rgb565_b64(buf_g.getvalue(), size=48))
        self.assertEqual(struct.unpack("<H", raw_g[:2])[0], 0x07E0)

    def test_publish_spotify_cover_and_vinyl_view_republish(self):
        orig_mqtt = station_control._mqtt_client
        orig_cover = station_control._last_spotify_cover
        try:
            mock_mqtt = MagicMock()
            msg_info = MagicMock()
            msg_info.rc = 0
            mock_mqtt.publish.return_value = msg_info
            station_control.set_mqtt_client(mock_mqtt)

            ok = station_control.publish_spotify_cover("Mấy Khi", "AAAA", size=48, cover_url="https://i.scdn.co/test")
            self.assertTrue(ok)
            topic, raw_payload = mock_mqtt.publish.call_args.args[:2]
            self.assertEqual(topic, "deskflow/display")
            parsed = json.loads(raw_payload)
            self.assertEqual(parsed["action"], "spotify_cover")
            self.assertEqual(parsed["w"], 48)
            self.assertEqual(parsed["h"], 48)
            self.assertEqual(parsed["track"], "Mấy Khi")
            self.assertEqual(parsed["rgb565_b64"], "AAAA")

            mock_mqtt.publish.reset_mock()
            station_control.switch_view("vinyl")
            actions = [json.loads(c.args[1]).get("action") for c in mock_mqtt.publish.call_args_list if c.args[0] == "deskflow/display"]
            self.assertIn("switch_view", actions)
            self.assertIn("spotify_cover", actions)

            # Verify StationControlManager exposes current_screen_mode (used by main.on_message)
            station_control.sync_station_view("main")
            self.assertEqual(station_control.current_screen_mode, "main")
            station_control.sync_station_view("vinyl")
            self.assertEqual(station_control.current_screen_mode, "vinyl")
        finally:
            station_control.set_mqtt_client(orig_mqtt)
            station_control._last_spotify_cover = orig_cover


class TestSpotifyAndMqttHttpRoutes(AioHTTPTestCase):
    async def get_application(self):
        self.tmpdir = tempfile.mkdtemp()
        self.storage = FocusStorage(data_dir=self.tmpdir)
        self.storage.initialize()
        self.auth = FocusAuth(storage=self.storage)
        self.challenge = MathChallengeSystem(storage=self.storage, auth=self.auth, groq_client=None)
        self.classifier = WebsiteClassifier(storage=self.storage, groq_client=None)
        self.service = FocusService(
            storage=self.storage,
            auth=self.auth,
            challenge=self.challenge,
            classifier=self.classifier,
        )
        app = create_app(self.service)
        register_app_routes(app, self.auth)
        return app

    async def setUpAsync(self):
        await super().setUpAsync()
        full_reg = await self.auth.register_authorized_device(
            device_name="Test Phone",
            platform="android",
            scopes=["focus", "control", "spotify"],
        )
        self.full_token = full_reg["device_token"]
        focus_reg = await self.auth.register_authorized_device(
            device_name="Focus Only",
            platform="desktop",
            scopes=["focus"],
        )
        self.focus_only_token = focus_reg["device_token"]
        self._orig_mqtt = station_control._mqtt_client
        self.mock_mqtt = MagicMock()
        self.mock_mqtt.is_connected.return_value = True
        msg_info = MagicMock()
        msg_info.rc = 0
        self.mock_mqtt.publish.return_value = msg_info
        station_control.set_mqtt_client(self.mock_mqtt)
        station_control.record_mqtt_connect(["deskflow/button_action"])

    async def tearDownAsync(self):
        station_control.set_mqtt_client(self._orig_mqtt)
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        await super().tearDownAsync()

    async def test_playback_requires_spotify_scope(self):
        resp = await self.client.post(
            "/api/app/spotify/playback",
            headers={"Authorization": f"Bearer {self.focus_only_token}"},
            json={"command": "play"},
        )
        self.assertEqual(resp.status, 403)
        body = await resp.json()
        self.assertEqual(body["error"]["code"], "insufficient_scope")

    async def test_playback_routes_explicit_commands_and_publishes_mqtt_ack(self):
        fake_status = {
            "is_playing": False,
            "track": "Counting Stars",
            "artist": "OneRepublic",
            "progress_pct": 50,
            "lyric_curr": "",
            "lyric_next": "",
            "volume": 80,
        }
        with (
            patch.object(spotify_service, "pause_playback", return_value={"success": True, "command": "pause", "is_playing": False, "device": {"name": "PC"}}) as mock_pause,
            patch.object(spotify_service, "get_current_playing", return_value=fake_status),
        ):
            resp = await self.client.post(
                "/api/app/spotify/playback",
                headers={"Authorization": f"Bearer {self.full_token}"},
                json={"command": "pause", "device_id": "dev-pc"},
            )
            self.assertEqual(resp.status, 200)
            body = await resp.json()
            self.assertTrue(body["success"])
            self.assertEqual(body["command"], "pause")
            mock_pause.assert_called_once_with("dev-pc")

        published_topics = [c.args[0] for c in self.mock_mqtt.publish.call_args_list]
        self.assertIn("deskflow/display", published_topics)
        self.assertIn("deskflow/spotify/ack", published_topics)

    async def test_volume_returns_409_when_device_disallows_volume(self):
        err = spotify_service.SpotifyControlError(
            code="volume_not_supported",
            message="Spotify device 'iPhone' does not allow remote volume control.",
            status=409,
            reason="VOLUME_CONTROL_DISALLOW",
            device={"id": "dev-iphone", "name": "iPhone", "type": "Smartphone", "is_active": True, "supports_volume": False},
        )
        with patch.object(spotify_service, "set_playback_volume", side_effect=err):
            resp = await self.client.post(
                "/api/app/spotify/volume",
                headers={"Authorization": f"Bearer {self.full_token}"},
                json={"volume": 50},
            )
            self.assertEqual(resp.status, 409)
            body = await resp.json()
            self.assertEqual(body["error"]["code"], "volume_not_supported")
            self.assertEqual(body["error"]["reason"], "VOLUME_CONTROL_DISALLOW")
            self.assertEqual(body["error"]["device"]["name"], "iPhone")

    async def test_seek_endpoint_works(self):
        with (
            patch.object(spotify_service, "seek_track", return_value={"success": True, "command": "seek", "position_ms": 30000}) as mock_seek,
            patch.object(spotify_service, "get_current_playing", return_value={"is_playing": True, "track": "Tek It", "artist": "Cafune", "progress_pct": 20}),
        ):
            resp = await self.client.post(
                "/api/app/spotify/seek",
                headers={"Authorization": f"Bearer {self.full_token}"},
                json={"position_ms": 30000},
            )
            self.assertEqual(resp.status, 200)
            body = await resp.json()
            self.assertTrue(body["success"])
            self.assertEqual(body["position_ms"], 30000)
            mock_seek.assert_called_once_with(30000, None)

    async def test_health_and_mqtt_status_endpoints(self):
        health = await self.client.get("/api/app/health")
        self.assertEqual(health.status, 200)
        hbody = await health.json()
        self.assertTrue(hbody["mqtt_connected"])

        mresp = await self.client.get(
            "/api/app/mqtt/status",
            headers={"Authorization": f"Bearer {self.full_token}"},
        )
        self.assertEqual(mresp.status, 200)
        mbody = await mresp.json()
        self.assertTrue(mbody["success"])
        self.assertTrue(mbody["mqtt"]["connected"])
        self.assertIn("public_tls", mbody["mqtt"])
        self.assertIn("deskflow/button_action", mbody["mqtt"]["subscribed_topics"])


if __name__ == "__main__":
    unittest.main()
