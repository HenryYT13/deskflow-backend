"""Regression tests for hardware-aware ESP32 OTA firmware variant selection & validation.

Covers every DeskFlow firmware variant:
- esp32s3-speaker-airplay (ESP32-S3 N16R8 + MAX98357A + AirPlay, chip_id=9, 0x640000 slot)
- esp32s3-standard        (ESP32-S3 N16R8 standard piezo fallback, chip_id=9, 0x640000 slot)
- esp32-classic           (ESP32-WROOM-32 Classic, chip_id=0, 0x1E0000 min_spiffs slot)

Verifies:
- MCU / hardware / variant detection priority & refusal on unknown hardware
- Exact GitHub Release asset selection (never falls back to esp32-classic.bin for S3!)
- ESP image header magic (0xE9), chip_id, esp_app_desc_t magic (0xABCD5432), partition slot limits,
  filename variant coherence, and SHA-256 verification against SHA256SUMS.txt
- Rejection of incompatible binaries on save, pull, and trigger_ota_flash (HTTP 400 / 409)
- Accurate surfacing of `failed:verification_unavailable` without weakening signed-OTA security
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

import ota_variants
from ota_variants import (
    ESP_APP_DESC_MAGIC,
    ESP_IMAGE_HEADER_MAGIC,
    FIRMWARE_VARIANTS,
    OtaCompatibilityError,
    detect_station_variant,
    inspect_esp_firmware_binary,
    parse_sha256sums,
    select_release_asset,
    validate_firmware_for_variant,
)


def make_synthetic_esp_app_bin(
    chip_id: int = 9,
    size: int = 40_960,
    magic: int = ESP_IMAGE_HEADER_MAGIC,
    desc_magic: int = ESP_APP_DESC_MAGIC,
    app_version: str = "4.0.1",
    project_name: str = "arduino-lib-builder",
    idf_ver: str = "v5.5.5",
) -> bytes:
    """Builds a minimal valid-header ESP-IDF/Arduino application .bin image for testing."""
    buf = bytearray(size)
    buf[0] = magic & 0xFF
    struct.pack_into("<H", buf, 12, chip_id)
    struct.pack_into("<I", buf, 32, desc_magic)
    buf[48 : 48 + len(app_version)] = app_version.encode("ascii")
    buf[80 : 80 + len(project_name)] = project_name.encode("ascii")
    buf[144 : 144 + len(idf_ver)] = idf_ver.encode("ascii")
    return bytes(buf)


V401_RELEASE_ASSETS = [
    {"name": "DeskFlow-4.0.1-android.apk", "browser_download_url": "https://example.invalid/android.apk"},
    {"name": "DeskFlow-4.0.1-esp32-classic.bin", "url": "https://api.github.com/repos/HenryYT13/deskflow-app/releases/assets/1"},
    {"name": "DeskFlow-4.0.1-esp32-classic-flash-package.zip", "url": "https://api.github.com/repos/HenryYT13/deskflow-app/releases/assets/2"},
    {"name": "DeskFlow-4.0.1-esp32s3-speaker-airplay.bin", "url": "https://api.github.com/repos/HenryYT13/deskflow-app/releases/assets/3"},
    {"name": "DeskFlow-4.0.1-esp32s3-standard.bin", "url": "https://api.github.com/repos/HenryYT13/deskflow-app/releases/assets/4"},
    {"name": "SHA256SUMS.txt", "url": "https://api.github.com/repos/HenryYT13/deskflow-app/releases/assets/5"},
]


class TestOtaVariantDetection(unittest.TestCase):
    def test_explicit_variant_wins_for_all_variants(self):
        for variant in ("esp32s3-speaker-airplay", "esp32s3-standard", "esp32-classic"):
            spec, source = detect_station_variant(
                device_status={"mcu": "esp32", "fw_variant": "esp32-classic"},
                requested_variant=variant,
            )
            self.assertEqual(spec.variant, variant)
            self.assertEqual(source, "explicit_request")

    def test_live_telemetry_detects_s3_speaker_airplay(self):
        spec, source = detect_station_variant(
            device_status={
                "mcu": "esp32s3",
                "chip_id": 9,
                "external_speaker": True,
                "airplay": True,
                "fw_variant": "esp32s3-speaker-airplay",
            }
        )
        self.assertEqual(spec.variant, "esp32s3-speaker-airplay")
        self.assertEqual(spec.chip_id, 9)
        self.assertEqual(source, "station_telemetry_variant")

    def test_live_telemetry_chip_id_without_fw_variant_string(self):
        spec_s3_spk, src1 = detect_station_variant(
            device_status={"chip_id": 9, "external_speaker": True, "airplay": False}
        )
        self.assertEqual(spec_s3_spk.variant, "esp32s3-speaker-airplay")
        self.assertEqual(src1, "station_telemetry_mcu")

        spec_s3_std, src2 = detect_station_variant(
            device_status={"chip_id": 9, "external_speaker": False, "airplay": False}
        )
        self.assertEqual(spec_s3_std.variant, "esp32s3-standard")
        self.assertEqual(src2, "station_telemetry_mcu")

        spec_classic, src3 = detect_station_variant(device_status={"chip_id": 0})
        self.assertEqual(spec_classic.variant, "esp32-classic")
        self.assertEqual(src3, "station_telemetry_mcu")

    def test_configured_profile_used_when_telemetry_absent(self):
        spec, source = detect_station_variant(
            device_status={"wifi_rssi": -60},
            device_settings={"ota_firmware_variant": "esp32s3-speaker-airplay"},
        )
        self.assertEqual(spec.variant, "esp32s3-speaker-airplay")
        self.assertEqual(source, "configured_station_profile")

    def test_env_default_used_when_no_telemetry_or_setting(self):
        with patch.dict(os.environ, {"DESKFLOW_OTA_DEFAULT_VARIANT": "esp32s3-standard"}):
            spec, source = detect_station_variant(device_status={}, device_settings={})
            self.assertEqual(spec.variant, "esp32s3-standard")
            self.assertEqual(source, "environment_default")

    def test_refuses_unknown_hardware_instead_of_guessing_classic(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DESKFLOW_OTA_DEFAULT_VARIANT", None)
            with self.assertRaises(OtaCompatibilityError) as ctx:
                detect_station_variant(device_status={}, device_settings={})
            self.assertEqual(ctx.exception.code, "unknown_target_hardware")

    def test_rejects_invalid_requested_variant(self):
        with self.assertRaises(OtaCompatibilityError) as ctx:
            detect_station_variant(requested_variant="esp8266-foo")
        self.assertEqual(ctx.exception.code, "invalid_firmware_variant")


class TestReleaseAssetSelection(unittest.TestCase):
    def test_selects_exact_bin_for_every_v401_variant(self):
        expected = {
            "esp32s3-speaker-airplay": "DeskFlow-4.0.1-esp32s3-speaker-airplay.bin",
            "esp32s3-standard": "DeskFlow-4.0.1-esp32s3-standard.bin",
            "esp32-classic": "DeskFlow-4.0.1-esp32-classic.bin",
        }
        for variant, expected_name in expected.items():
            bin_asset, sums_asset = select_release_asset(V401_RELEASE_ASSETS, FIRMWARE_VARIANTS[variant])
            self.assertEqual(bin_asset["name"], expected_name)
            self.assertIsNotNone(sums_asset)
            self.assertEqual(sums_asset["name"], "SHA256SUMS.txt")

    def test_never_falls_back_to_classic_when_s3_asset_missing(self):
        classic_only_assets = [
            {"name": "DeskFlow-4.0.1-esp32-classic.bin", "url": "https://example.invalid/classic.bin"},
            {"name": "khkt.ino.bin", "url": "https://example.invalid/khkt.bin"},
        ]
        for s3_variant in ("esp32s3-speaker-airplay", "esp32s3-standard"):
            with self.assertRaises(OtaCompatibilityError) as ctx:
                select_release_asset(classic_only_assets, FIRMWARE_VARIANTS[s3_variant])
            self.assertEqual(ctx.exception.code, "variant_asset_not_found")

    def test_ignores_bootloader_partitions_and_merged_bins(self):
        assets = [
            {"name": "DeskFlow-4.0.1-esp32s3-speaker-airplay-bootloader.bin"},
            {"name": "DeskFlow-4.0.1-esp32s3-speaker-airplay-partitions.bin"},
            {"name": "DeskFlow-4.0.1-esp32s3-speaker-airplay-merged.bin"},
        ]
        with self.assertRaises(OtaCompatibilityError) as ctx:
            select_release_asset(assets, FIRMWARE_VARIANTS["esp32s3-speaker-airplay"])
        self.assertEqual(ctx.exception.code, "variant_asset_not_found")

    def test_parse_sha256sums(self):
        h1 = "a" * 64
        h2 = "B" * 64
        parsed = parse_sha256sums(
            f"# comment\n{h1}  DeskFlow-4.0.1-esp32s3-speaker-airplay.bin\n"
            f"{h2} *artifacts/DeskFlow-4.0.1-esp32-classic.bin\n"
        )
        self.assertEqual(parsed["deskflow-4.0.1-esp32s3-speaker-airplay.bin"], h1)
        self.assertEqual(parsed["deskflow-4.0.1-esp32-classic.bin"], h2.lower())


class TestBinaryCompatibilityValidation(unittest.TestCase):
    def test_valid_binaries_pass_for_all_three_variants(self):
        cases = [
            ("esp32s3-speaker-airplay", 9, "DeskFlow-4.0.1-esp32s3-speaker-airplay.bin", 120_000),
            ("esp32s3-standard", 9, "DeskFlow-4.0.1-esp32s3-standard.bin", 110_000),
            ("esp32-classic", 0, "DeskFlow-4.0.1-esp32-classic.bin", 100_000),
        ]
        for variant, chip_id, fname, size in cases:
            raw = make_synthetic_esp_app_bin(chip_id=chip_id, size=size)
            sha = hashlib.sha256(raw).hexdigest()
            res = validate_firmware_for_variant(
                raw,
                FIRMWARE_VARIANTS[variant],
                filename=fname,
                expected_sha256=sha,
            )
            self.assertEqual(res["firmware_variant"], variant)
            self.assertEqual(res["chip_id"], chip_id)
            self.assertTrue(res["sha256_verified"])

    def test_rejects_classic_binary_for_esp32s3(self):
        classic_bin = make_synthetic_esp_app_bin(chip_id=0)
        with self.assertRaises(OtaCompatibilityError) as ctx:
            validate_firmware_for_variant(
                classic_bin,
                FIRMWARE_VARIANTS["esp32s3-speaker-airplay"],
                filename="DeskFlow-4.0.1-esp32-classic.bin",
            )
        self.assertEqual(ctx.exception.code, "chip_id_mismatch")

    def test_rejects_esp32s3_binary_for_classic(self):
        s3_bin = make_synthetic_esp_app_bin(chip_id=9)
        with self.assertRaises(OtaCompatibilityError) as ctx:
            validate_firmware_for_variant(
                s3_bin,
                FIRMWARE_VARIANTS["esp32-classic"],
                filename="DeskFlow-4.0.1-esp32s3-speaker-airplay.bin",
            )
        self.assertEqual(ctx.exception.code, "chip_id_mismatch")

    def test_rejects_s3_standard_filename_for_s3_speaker_airplay(self):
        s3_bin = make_synthetic_esp_app_bin(chip_id=9)
        with self.assertRaises(OtaCompatibilityError) as ctx:
            validate_firmware_for_variant(
                s3_bin,
                FIRMWARE_VARIANTS["esp32s3-speaker-airplay"],
                filename="DeskFlow-4.0.1-esp32s3-standard.bin",
            )
        self.assertEqual(ctx.exception.code, "variant_filename_mismatch")

    def test_rejects_invalid_magic_and_bootloader_image(self):
        bad_magic = make_synthetic_esp_app_bin(chip_id=9, magic=0x00)
        with self.assertRaises(OtaCompatibilityError) as ctx1:
            inspect_esp_firmware_binary(bad_magic)
        self.assertEqual(ctx1.exception.code, "invalid_esp_image_header")

        no_app_desc = make_synthetic_esp_app_bin(chip_id=9, desc_magic=0x11223344)
        with self.assertRaises(OtaCompatibilityError) as ctx2:
            inspect_esp_firmware_binary(no_app_desc)
        self.assertEqual(ctx2.exception.code, "invalid_esp_app_desc")

    def test_rejects_partition_overflow(self):
        # Classic min_spiffs slot is 0x1E0000 (1,966,080 bytes)
        oversized_classic = make_synthetic_esp_app_bin(chip_id=0, size=0x1E0000 + 4096)
        with self.assertRaises(OtaCompatibilityError) as ctx:
            validate_firmware_for_variant(
                oversized_classic,
                FIRMWARE_VARIANTS["esp32-classic"],
                filename="DeskFlow-4.0.1-esp32-classic.bin",
            )
        self.assertEqual(ctx.exception.code, "partition_overflow")

        # Station-reported smaller slot also enforced
        s3_bin = make_synthetic_esp_app_bin(chip_id=9, size=100_000)
        with self.assertRaises(OtaCompatibilityError) as ctx2:
            validate_firmware_for_variant(
                s3_bin,
                FIRMWARE_VARIANTS["esp32s3-speaker-airplay"],
                filename="DeskFlow-4.0.1-esp32s3-speaker-airplay.bin",
                station_ota_slot_bytes=65_536,
            )
        self.assertEqual(ctx2.exception.code, "partition_overflow")

    def test_rejects_sha256_mismatch(self):
        s3_bin = make_synthetic_esp_app_bin(chip_id=9)
        with self.assertRaises(OtaCompatibilityError) as ctx:
            validate_firmware_for_variant(
                s3_bin,
                FIRMWARE_VARIANTS["esp32s3-speaker-airplay"],
                filename="DeskFlow-4.0.1-esp32s3-speaker-airplay.bin",
                expected_sha256="0" * 64,
            )
        self.assertEqual(ctx.exception.code, "sha256_mismatch")

    def test_signed_ecdsa_p256_manifest_verification_and_rejection(self):
        import subprocess
        import time

        s3_bin = make_synthetic_esp_app_bin(chip_id=9, size=40_960)
        sha = hashlib.sha256(s3_bin).hexdigest()
        now = int(time.time())

        with tempfile.TemporaryDirectory() as td:
            key_pem = os.path.join(td, "test.pem")
            pub_der = os.path.join(td, "test.pub.der")
            msg_path = os.path.join(td, "msg.txt")
            subprocess.run(
                ["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", key_pem],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            subprocess.run(
                ["openssl", "ec", "-in", key_pem, "-pubout", "-outform", "DER", "-out", pub_der],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            pub_bytes = open(pub_der, "rb").read()
            key_id = hashlib.sha256(pub_bytes).hexdigest()

            unsigned = (
                f"DeskFlow OTA 1\ntarget=esp32-s3\nversion=4.0.2\nsecurity_version=2\n"
                f"size_bytes={len(s3_bin)}\nsha256={sha}\nkey_id={key_id}\n"
                f"issued_at={now - 60}\nexpires_at={now + 3600}\n"
            ).encode("ascii")
            open(msg_path, "wb").write(unsigned)
            sig = subprocess.check_output(["openssl", "dgst", "-sha256", "-sign", key_pem, msg_path])
            signed_manifest = unsigned + b"signature=" + sig.hex().encode("ascii") + b"\n"

            parsed = ota_variants.parse_and_verify_signed_manifest(
                signed_manifest,
                FIRMWARE_VARIANTS["esp32s3-speaker-airplay"],
                expected_sha256=sha,
                expected_size_bytes=len(s3_bin),
                trusted_spki_der=pub_bytes,
                now_ts=now,
            )
            self.assertEqual(parsed["version"], "4.0.2")
            self.assertEqual(parsed["security_version"], 2)

            # Tampered signature must fail
            bad_manifest = signed_manifest[:-4] + b"00\n"
            with self.assertRaises(OtaCompatibilityError) as ctx_bad:
                ota_variants.parse_and_verify_signed_manifest(
                    bad_manifest,
                    FIRMWARE_VARIANTS["esp32s3-speaker-airplay"],
                    expected_sha256=sha,
                    expected_size_bytes=len(s3_bin),
                    trusted_spki_der=pub_bytes,
                    now_ts=now,
                )
            self.assertEqual(ctx_bad.exception.code, "manifest_signature_invalid")

            # Classic target must be rejected for S3
            with self.assertRaises(OtaCompatibilityError) as ctx_tgt:
                ota_variants.parse_and_verify_signed_manifest(
                    signed_manifest,
                    FIRMWARE_VARIANTS["esp32-classic"],
                    expected_sha256=sha,
                    expected_size_bytes=len(s3_bin),
                    trusted_spki_der=pub_bytes,
                    now_ts=now,
                )
            self.assertEqual(ctx_tgt.exception.code, "manifest_target_mismatch")


try:
    from aiohttp.test_utils import AioHTTPTestCase
    from focus_mode.api import create_app
    from focus_mode.app_routes import register_app_routes
    from focus_mode.auth import FocusAuth
    from focus_mode.challenge import MathChallengeSystem
    from focus_mode.classifier import WebsiteClassifier
    from focus_mode.service import FocusService
    from focus_mode.storage import FocusStorage
    from station_control import StationControlManager

    HAS_AIOHTTP = True
except ImportError:
    HAS_AIOHTTP = False


if HAS_AIOHTTP:
    class TestStationControlOtaAndRoutes(AioHTTPTestCase):
        async def get_application(self):
            self.tmp_dir = tempfile.mkdtemp(prefix="deskflow_ota_test_")
            self.svc = StationControlManager()
            self.svc._ota_dir = os.path.join(self.tmp_dir, "ota")
            self.svc._settings_file = os.path.join(self.tmp_dir, "station_settings.json")
            self.svc.device_status = {
                "fw_version": "4.0.1",
                "wifi_rssi": -52,
                "mcu": "esp32s3",
                "chip_id": 9,
                "external_speaker": True,
                "airplay": True,
                "fw_variant": "esp32s3-speaker-airplay",
                "ota_slot_bytes": 0x640000,
            }
            self.svc.device_settings = {"ota_firmware_variant": "esp32s3-speaker-airplay"}
            self.svc._ota_status = {
                "has_firmware": False,
                "version": None,
                "filename": None,
                "sha256": None,
                "sha256_verified": False,
                "size_bytes": 0,
                "target_mcu": None,
                "firmware_variant": None,
                "partition_layout": None,
                "uploaded_at": None,
                "last_flash_at": None,
                "station_progress": "idle",
            }
            self.svc.mqtt_publish = MagicMock(return_value=True)

            self.storage = FocusStorage(data_dir=self.tmp_dir)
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
            full_reg = await self.auth.register_authorized_device(
                device_name="TestClient",
                platform="web",
                scopes=["control", "focus", "spotify"],
            )
            self.auth_headers = {"Authorization": f"Bearer {full_reg['device_token']}"}

            app = create_app(self.service)
            self._patch_sc = patch("focus_mode.app_routes.station_control", self.svc)
            self._patch_sc.start()
            register_app_routes(app, self.auth)
            return app

        async def tearDownAsync(self):
            self._patch_sc.stop()
            shutil.rmtree(self.tmp_dir, ignore_errors=True)
            await super().tearDownAsync()

        async def test_check_update_pulls_s3_speaker_airplay_and_verifies_sha256(self):
            s3_bin = make_synthetic_esp_app_bin(chip_id=9, size=65_536)
            s3_sha = hashlib.sha256(s3_bin).hexdigest()
            classic_bin = make_synthetic_esp_app_bin(chip_id=0, size=50_000)
            classic_sha = hashlib.sha256(classic_bin).hexdigest()
            sums_txt = (
                f"{classic_sha}  DeskFlow-4.0.1-esp32-classic.bin\n"
                f"{s3_sha}  DeskFlow-4.0.1-esp32s3-speaker-airplay.bin\n"
            ).encode("utf-8")

            fake_rel_resp = MagicMock(status_code=200)
            fake_rel_resp.json.return_value = {
                "tag_name": "v4.0.1",
                "html_url": "https://github.com/HenryYT13/deskflow-app/releases/tag/v4.0.1",
                "assets": V401_RELEASE_ASSETS,
            }

            async def fake_dl(client, asset, gh_tok):
                if asset["name"] == "SHA256SUMS.txt":
                    return sums_txt
                if asset["name"] == "DeskFlow-4.0.1-esp32s3-speaker-airplay.bin":
                    return s3_bin
                raise AssertionError(f"Unexpected asset downloaded: {asset['name']}")

            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(return_value=fake_rel_resp)
            mock_client_ctx = MagicMock()
            mock_client_ctx.__aenter__ = AsyncMock(return_value=mock_client_instance)
            mock_client_ctx.__aexit__ = AsyncMock(return_value=False)

            with patch("station_control.httpx.AsyncClient", return_value=mock_client_ctx), \
                 patch.object(self.svc, "_download_github_asset", side_effect=fake_dl):
                resp = await self.client.post(
                    "/api/app/control/ota/check-update",
                    headers=self.auth_headers,
                    json={"auto_pull": True, "auto_flash": False, "force": True},
                )
                self.assertEqual(resp.status, 200)
                body = await resp.json()
                self.assertEqual(body["asset_name"], "DeskFlow-4.0.1-esp32s3-speaker-airplay.bin")
                self.assertEqual(body["firmware_variant"], "esp32s3-speaker-airplay")
                self.assertEqual(body["target_mcu"], "esp32s3")
                self.assertEqual(body["sha256"], s3_sha)
                self.assertTrue(body["sha256_verified"])
                self.assertTrue(body["pulled"])
                self.assertFalse(body["flashed"])

        async def test_upload_rejects_classic_bin_for_s3_station_with_http_400(self):
            classic_bin = make_synthetic_esp_app_bin(chip_id=0)
            resp = await self.client.post(
                "/api/app/control/ota/upload?version=4.0.1",
                headers={**self.auth_headers, "X-Filename": "DeskFlow-4.0.1-esp32-classic.bin"},
                data=classic_bin,
            )
            self.assertEqual(resp.status, 400)
            body = await resp.json()
            self.assertEqual(body["error"]["code"], "chip_id_mismatch")

        async def test_flash_rejects_incompatible_cached_binary_with_http_409(self):
            # Simulate a poisoned legacy cache containing an esp32-classic binary on disk
            os.makedirs(self.svc._ota_dir, exist_ok=True)
            classic_bin = make_synthetic_esp_app_bin(chip_id=0)
            with open(os.path.join(self.svc._ota_dir, "firmware_latest.bin"), "wb") as f:
                f.write(classic_bin)
            self.svc._ota_status.update({
                "has_firmware": True,
                "filename": "DeskFlow-4.0.1-esp32-classic.bin",
                "sha256": hashlib.sha256(classic_bin).hexdigest(),
            })

            resp = await self.client.post("/api/app/control/ota/flash", headers=self.auth_headers)
            self.assertEqual(resp.status, 409)
            body = await resp.json()
            self.assertEqual(body["error"]["code"], "chip_id_mismatch")
            self.svc.mqtt_publish.assert_not_called()

        async def test_ota_status_explains_verification_unavailable(self):
            self.svc.record_ota_progress("failed:verification_unavailable")
            resp = await self.client.get("/api/app/control/ota/status", headers=self.auth_headers)
            self.assertEqual(resp.status, 200)
            body = await resp.json()
            data = body.get("data", body)
            self.assertEqual(data["station_progress"], "failed:verification_unavailable")
            self.assertEqual(data["ota_verification_mode"], "signed_manifest_required")
            self.assertIn("ECDSA P-256", data["ota_verification_note"])
            self.assertEqual(data["detected_hardware"]["firmware_variant"], "esp32s3-speaker-airplay")

        async def test_check_update_selects_s3_standard_and_classic_variants_explicitly(self):
            cases = [
                ("esp32s3-standard", 9, "DeskFlow-4.0.1-esp32s3-standard.bin"),
                ("esp32-classic", 0, "DeskFlow-4.0.1-esp32-classic.bin"),
            ]
            for variant, chip_id, expected_fname in cases:
                bin_bytes = make_synthetic_esp_app_bin(chip_id=chip_id, size=50_000)
                bin_sha = hashlib.sha256(bin_bytes).hexdigest()
                sums_txt = f"{bin_sha}  {expected_fname}\n".encode("utf-8")

                fake_rel_resp = MagicMock(status_code=200)
                fake_rel_resp.json.return_value = {
                    "tag_name": "v4.0.1",
                    "html_url": "https://github.com/HenryYT13/deskflow-app/releases/tag/v4.0.1",
                    "assets": V401_RELEASE_ASSETS,
                }

                async def fake_dl(client, asset, gh_tok, _sums=sums_txt, _bin=bin_bytes, _fname=expected_fname):
                    if asset["name"] == "SHA256SUMS.txt":
                        return _sums
                    if asset["name"] == _fname:
                        return _bin
                    raise AssertionError(f"Unexpected asset downloaded: {asset['name']}")

                mock_client_instance = AsyncMock()
                mock_client_instance.get = AsyncMock(return_value=fake_rel_resp)
                mock_client_ctx = MagicMock()
                mock_client_ctx.__aenter__ = AsyncMock(return_value=mock_client_instance)
                mock_client_ctx.__aexit__ = AsyncMock(return_value=False)

                with patch("station_control.httpx.AsyncClient", return_value=mock_client_ctx), \
                     patch.object(self.svc, "_download_github_asset", side_effect=fake_dl):
                    resp = await self.client.post(
                        "/api/app/control/ota/check-update",
                        headers=self.auth_headers,
                        json={"auto_pull": True, "auto_flash": False, "force": True, "variant": variant},
                    )
                    self.assertEqual(resp.status, 200)
                    body = await resp.json()
                    self.assertEqual(body["asset_name"], expected_fname)
                    self.assertEqual(body["firmware_variant"], variant)
                    self.assertEqual(body["sha256"], bin_sha)
                    self.assertTrue(body["sha256_verified"])

        async def test_ota_target_endpoint_persists_variant(self):
            resp = await self.client.post(
                "/api/app/control/ota/target",
                headers=self.auth_headers,
                json={"variant": "esp32s3-standard"},
            )
            self.assertEqual(resp.status, 200)
            body = await resp.json()
            self.assertEqual(body["target"]["firmware_variant"], "esp32s3-standard")
            self.assertEqual(self.svc.device_settings["ota_firmware_variant"], "esp32s3-standard")

        async def test_check_update_skips_unsigned_latest_release_and_picks_signed_release(self):
            s3_bin = make_synthetic_esp_app_bin(chip_id=9, size=50_000)
            s3_sha = hashlib.sha256(s3_bin).hexdigest()
            asset_name = "DeskFlow-4.0.8-esp32s3-speaker-airplay-experimental.bin"
            manifest_name = "DeskFlow-4.0.8-esp32s3-speaker-airplay-experimental.manifest"
            sums_txt = f"{s3_sha}  {asset_name}\n".encode("utf-8")

            unsigned_latest = {
                "tag_name": "v4.0.11",
                "draft": False,
                "prerelease": False,
                "html_url": "https://github.com/HenryYT13/deskflow-app/releases/tag/v4.0.11",
                "assets": [
                    {"name": "esp32-s3.bin", "url": "https://api.github.com/assets/991"},
                ],
            }
            signed_v408 = {
                "tag_name": "v4.0.8",
                "draft": False,
                "prerelease": False,
                "html_url": "https://github.com/HenryYT13/deskflow-app/releases/tag/v4.0.8",
                "body": "Signed v4.0.8 release",
                "assets": [
                    {"name": asset_name, "url": "https://api.github.com/assets/801"},
                    {"name": manifest_name, "url": "https://api.github.com/assets/802"},
                    {"name": "SHA256SUMS.txt", "url": "https://api.github.com/assets/803"},
                ],
            }

            async def fake_get(url, headers=None):
                m = MagicMock(status_code=200)
                if url.endswith("/releases/latest"):
                    m.json.return_value = unsigned_latest
                else:
                    m.json.return_value = [unsigned_latest, signed_v408]
                return m

            async def fake_dl(client, asset, gh_tok):
                if asset["name"] == "SHA256SUMS.txt":
                    return sums_txt
                if asset["name"] == asset_name:
                    return s3_bin
                if asset["name"] == manifest_name:
                    return b"DeskFlow OTA 1\n"
                raise AssertionError(f"Unexpected asset downloaded: {asset['name']}")

            mock_client_instance = AsyncMock()
            mock_client_instance.get = AsyncMock(side_effect=fake_get)
            mock_client_ctx = MagicMock()
            mock_client_ctx.__aenter__ = AsyncMock(return_value=mock_client_instance)
            mock_client_ctx.__aexit__ = AsyncMock(return_value=False)

            with patch("station_control.httpx.AsyncClient", return_value=mock_client_ctx), \
                 patch.object(self.svc, "_download_github_asset", side_effect=fake_dl), \
                 patch.object(self.svc, "save_ota_manifest", return_value={"security_version": 5}):
                resp = await self.client.post(
                    "/api/app/control/ota/check-update",
                    headers=self.auth_headers,
                    json={"auto_pull": True, "auto_flash": False, "force": True, "variant": "esp32s3-speaker-airplay"},
                )
                self.assertEqual(resp.status, 200)
                body = await resp.json()
                self.assertEqual(body["latest_version"], "4.0.8")
                self.assertEqual(body["asset_name"], asset_name)
                self.assertEqual(body["sha256"], s3_sha)
                self.assertTrue(body["sha256_verified"])


if __name__ == "__main__":
    unittest.main()
