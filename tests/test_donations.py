from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from donations import (
    COMPLETED,
    DonationStore,
    build_vietqr_emvco_payload,
    crc16_ccitt_false,
    render_vietqr_png,
    resolve_bank_bin,
    verify_sepay_api_key,
    verify_sepay_signature,
    verify_sepay_webhook_auth,
)


class DonationStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._env_patch = patch.dict(
            os.environ,
            {
                "SEPAY_DONATION_ACCOUNT": "",
                "SEPAY_DONATION_BANK": "",
                "SEPAY_DONATION_MEMO_PREFIX": "",
                "SEPAY_DONATION_STATION_CODE": "",
            },
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = DonationStore(f"{self.tempdir.name}/donations.json")

    async def asyncTearDown(self) -> None:
        self.tempdir.cleanup()

    async def test_free_amount_distinct_random_codes_and_multiple_transfers_on_saved_qr(self) -> None:
        with patch.dict(os.environ, {"SEPAY_DONATION_ACCOUNT": "012345678901", "SEPAY_DONATION_BANK": "VietinBank"}):
            d_a, tok_a = await self.store.create_with_token(origin_client_id="client:A", origin_platform="web", reuse_active=True)
            d_b, tok_b = await self.store.create_with_token(origin_client_id="client:B", origin_platform="android", reuse_active=True)
            self.assertNotEqual(d_a.payment_code, d_b.payment_code)
            self.assertTrue(d_a.payment_code.startswith("DFD") and len(d_a.payment_code) == 11)
            self.assertTrue(d_b.payment_code.startswith("DFD") and len(d_b.payment_code) == 11)

            # Reuse active session must NOT regenerate reference
            d_a_reused, _ = await self.store.create_with_token(
                origin_client_id="client:A",
                origin_platform="web",
                existing_session_token=tok_a,
                reuse_active=True,
            )
            self.assertEqual(d_a_reused.id, d_a.id)
            self.assertEqual(d_a_reused.payment_code, d_a.payment_code)

            # Explicit refresh creates a new unique reference while keeping old reference valid
            d_a_new, _ = await self.store.create_with_token(
                origin_client_id="client:A",
                origin_platform="web",
                existing_session_token=tok_a,
                reuse_active=False,
            )
            self.assertNotEqual(d_a_new.payment_code, d_a.payment_code)

            # Transfer #1 using OLD saved QR reference (even after refresh!) -> MUST succeed
            v1 = await self.store.process_sepay_event_detailed({
                "id": 1001,
                "code": d_a.payment_code,
                "transferAmount": 20_000,
                "transferType": "in",
                "accountNumber": "012345678901",
            })
            self.assertTrue(v1["success"] and v1["newly_confirmed"])

            # Duplicate webhook for tx 1001 -> idempotent, newly_confirmed=False
            v1_dup = await self.store.process_sepay_event_detailed({
                "id": 1001,
                "code": d_a.payment_code,
                "transferAmount": 20_000,
                "transferType": "in",
                "accountNumber": "012345678901",
            })
            self.assertTrue(v1_dup["success"])
            self.assertFalse(v1_dup["newly_confirmed"])

            # Transfer #2: SECOND genuine transfer reusing the SAME downloaded QR (different tx id & amount!)
            v2 = await self.store.process_sepay_event_detailed({
                "id": 1002,
                "code": None,
                "content": f"CHUYEN TIEN {d_a.payment_code} UNG HO",
                "transferAmount": 55_000,
                "transferType": "in",
                "accountNumber": "012345678901",
            })
            self.assertTrue(v2["success"] and v2["newly_confirmed"])
            self.assertEqual(v2["amount_vnd"], 55_000)

            # Client A sees both personal confirmations; Client B sees ZERO personal confirmations
            confs_a = await self.store.list_confirmations_for_owner(session_token=tok_a)
            confs_b = await self.store.list_confirmations_for_owner(session_token=tok_b)
            self.assertEqual([c["amount_vnd"] for c in confs_a], [20_000, 55_000])
            self.assertEqual(confs_b, [])

            # Reconnect replay after first confirmation returns ONLY the missed second confirmation
            missed_a = await self.store.list_confirmations_for_owner(
                session_token=tok_a, after_confirmation_id=confs_a[0]["id"]
            )
            self.assertEqual([c["amount_vnd"] for c in missed_a], [55_000])

            # Global stats reflect both verified transfers (and zero duplicates)
            self.assertEqual(await self.store.statistics(), {"completed_count": 2, "completed_amount_vnd": 75_000})

    async def test_unmatched_and_unrelated_events_are_rejected(self) -> None:
        with patch.dict(os.environ, {"SEPAY_DONATION_ACCOUNT": "012345678901"}):
            donation = await self.store.create(None, None, None, True)
            event = {"code": donation.payment_code, "transferAmount": 50_000,
                     "transferType": "in", "accountNumber": "012345678901"}
            cases = [
                ({"transferType": "out"}, "not_incoming"),
                ({"accountNumber": "999999999999"}, "wrong_account"),
                ({"transferAmount": True}, "invalid_amount"),
                ({"transferAmount": 0}, "invalid_amount"),
                ({"transferAmount": 1.5}, "invalid_amount"),
                ({"code": None, "content": "CHUYEN TIEN AN TRUA"}, "missing_code"),
                ({"code": "DFDUNKNOWN1"}, "unknown_code"),
            ]
            for event_id, (changes, reason) in enumerate(cases, 1):
                self.assertFalse(await self.store.process_sepay_event({**event, **changes, "id": event_id}))
                self.assertFalse(await self.store.process_sepay_event({**event, **changes, "id": event_id}))
                self.assertEqual(self.store._state["events"][str(event_id)]["reason"], reason)
            self.assertEqual(await self.store.statistics(), {"completed_count": 0, "completed_amount_vnd": 0})

    async def test_legacy_exact_amount_matching_preserved(self) -> None:
        donation = await self.store.create(50_000, "Donor", "Thanks", False)
        wrong = {"id": 8, "transferType": "in", "code": donation.payment_code, "transferAmount": 49_999}
        self.assertFalse(await self.store.process_sepay_event(wrong))
        self.assertEqual((await self.store.get(donation.id)).status, "pending")

        exact = {"id": 9, "transferType": "in", "code": donation.payment_code, "transferAmount": 50_000}
        self.assertTrue(await self.store.process_sepay_event(exact))
        self.assertTrue(await self.store.process_sepay_event(exact))
        self.assertEqual((await self.store.get(donation.id)).status, COMPLETED)

    async def test_local_vietqr_png_and_esp32_unique_sessions(self) -> None:
        from PIL import Image

        env = {
            "SEPAY_DONATION_BANK": "VietinBank",
            "SEPAY_DONATION_ACCOUNT": "012345678901",
            "SEPAY_DONATION_MEMO_PREFIX": "SEVQR TKPDFP",
        }
        with patch.dict(os.environ, env, clear=False):
            s1 = await self.store.ensure_esp32_session("1ce4cbafd17c")
            s1_again = await self.store.ensure_esp32_session("1ce4cbafd17c")
            s2 = await self.store.ensure_esp32_session("aabbccddeeff")
            self.assertEqual(s1.payment_code, s1_again.payment_code)
            self.assertNotEqual(s1.payment_code, s2.payment_code)
            self.assertNotEqual(s1.payment_code, "DFDSTATION1")

            emvco = s1.emvco_payload()
            self.assertIsNotNone(emvco)
            assert emvco is not None
            # Verify EMVCo tags: no Tag 54, valid CRC-16
            idx = 0
            tags: dict[str, str] = {}
            while idx < len(emvco):
                tag = emvco[idx : idx + 2]
                length = int(emvco[idx + 2 : idx + 4])
                tags[tag] = emvco[idx + 4 : idx + 4 + length]
                idx += 4 + length
            self.assertNotIn("54", tags)
            self.assertEqual(tags["01"], "11")
            self.assertEqual(tags["53"], "704")
            self.assertEqual(tags["58"], "VN")
            self.assertEqual(tags["63"], crc16_ccitt_false(emvco[:-4].encode("ascii")))

            png_bytes = render_vietqr_png(emvco, box_size=12, border=4)
            img = Image.open(io.BytesIO(png_bytes))
            self.assertEqual(img.format, "PNG")
            self.assertGreaterEqual(img.width, 400)
            self.assertEqual(img.width, img.height)
            # Check top-left quiet zone is pure white (255, 255, 255)
            self.assertEqual(img.getpixel((0, 0)), (255, 255, 255))
            self.assertEqual(img.getpixel((47, 47)), (255, 255, 255))

            esp_cfg = s1.esp32_payload({"completed_count": 3, "completed_amount_vnd": 90_000})
            self.assertTrue(esp_cfg["configured"])
            self.assertEqual(esp_cfg["payment_code"], s1.payment_code)
            self.assertGreaterEqual(esp_cfg["qr_size"], 29)
            self.assertEqual(resolve_bank_bin("VietinBank"), "970415")

    def test_webhook_auth_supports_apikey_and_hmac(self) -> None:
        raw = json.dumps({"id": 7}, separators=(",", ":")).encode()
        ts = str(int(time.time()))
        secret = "test-secret"
        sig = "sha256=" + hmac.new(secret.encode(), ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
        self.assertTrue(verify_sepay_signature(raw, sig, ts, secret))
        self.assertFalse(verify_sepay_signature(raw, sig, "0", secret))
        self.assertTrue(verify_sepay_api_key("Apikey test-secret", secret))
        self.assertFalse(verify_sepay_api_key("Bearer test-secret", secret))
        self.assertTrue(verify_sepay_webhook_auth(raw, {"Authorization": "Apikey test-secret"}, secret))
        self.assertTrue(verify_sepay_webhook_auth(raw, {"X-SePay-Signature": sig, "X-SePay-Timestamp": ts}, secret))
        self.assertFalse(verify_sepay_webhook_auth(raw, {}, secret))


class DonationPrivateRoutingAndWebPushTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_confirmations_station_scoping_png_download_and_web_push(self) -> None:
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from focus_mode.app_routes import AppApiHandler
        from station_control import station_control

        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)

        published: list[tuple[str, dict, bool]] = []
        orig_publish = station_control.mqtt_publish
        orig_client = station_control._mqtt_client

        def fake_publish(topic: str, payload: str, qos: int = 1, retain: bool = False):
            published.append((topic, json.loads(payload), retain))
            return True

        station_control._mqtt_client = object()
        station_control.mqtt_publish = fake_publish  # type: ignore[method-assign]
        self.addCleanup(lambda: setattr(station_control, "mqtt_publish", orig_publish))
        self.addCleanup(lambda: setattr(station_control, "_mqtt_client", orig_client))

        push_calls: list[dict] = []

        async def fake_web_push(store, **kwargs):
            push_calls.append(kwargs)
            return 1

        class _DummyAuth:
            pass

        env = {
            "DONATION_DATA_FILE": f"{tempdir.name}/donations.json",
            "DONATION_PUSH_SUBS_FILE": f"{tempdir.name}/push_subs.json",
            "SEPAY_DONATION_ACCOUNT": "012345678901",
            "SEPAY_DONATION_BANK": "VietinBank",
            "SEPAY_DONATION_MEMO_PREFIX": "SEVQR TKPDFP",
            "SEPAY_DONATION_WEBHOOK_SECRET": "test-sepay-secret",
            "VAPID_PUBLIC_KEY": "BTestPublicKey123",
            "VAPID_PRIVATE_KEY": "TestPrivateKey123",
        }
        with patch.dict(os.environ, env, clear=True), patch("focus_mode.app_routes.dispatch_donation_web_push", side_effect=fake_web_push):
            handler = AppApiHandler(auth=_DummyAuth())  # type: ignore[arg-type]
            app = web.Application()
            app.router.add_post("/api/donations", handler.handle_donation_create)
            app.router.add_get("/api/donations/statistics", handler.handle_donation_statistics)
            app.router.add_get("/api/donations/confirmations", handler.handle_donation_confirmations)
            app.router.add_get("/api/donations/push/vapid-public-key", handler.handle_donation_vapid_key)
            app.router.add_post("/api/donations/push/subscribe", handler.handle_donation_push_subscribe)
            app.router.add_get("/api/donations/{donation_id}/payment-qr", handler.handle_donation_qr)
            app.router.add_post("/api/webhooks/sepay/donations", handler.handle_donation_sepay_webhook)

            async with TestClient(TestServer(app)) as client:
                # 1. Two independent clients open Donate -> distinct unique references
                r_a = await client.post("/api/donations", json={"client_id": "web_A", "platform": "web"})
                r_b = await client.post("/api/donations", json={"client_id": "web_B", "platform": "ios"})
                self.assertEqual(r_a.status, 201)
                self.assertEqual(r_b.status, 201)
                da = await r_a.json()
                db = await r_b.json()
                self.assertNotEqual(da["donation"]["payment_code"], db["donation"]["payment_code"])
                self.assertTrue(da["session_token"])

                # 2. Local server-side PNG download works without external provider
                qr_resp = await client.get(f"/api/donations/{da['donation']['id']}/payment-qr?download=1")
                self.assertEqual(qr_resp.status, 200)
                self.assertEqual(qr_resp.content_type, "image/png")
                self.assertIn("attachment; filename=\"deskflow-vietqr-", qr_resp.headers.get("Content-Disposition", ""))
                png_data = await qr_resp.read()
                self.assertTrue(png_data.startswith(b"\x89PNG\r\n\x1a\n"))

                # 3. Unauthenticated confirmations access -> 401
                unauth = await client.get("/api/donations/confirmations")
                self.assertEqual(unauth.status, 401)

                # 4. Subscribe Client A to Web Push
                sub_resp = await client.post(
                    "/api/donations/push/subscribe",
                    json={
                        "client_id": "web_A",
                        "session_token": da["session_token"],
                        "lang": "vi",
                        "subscription": {
                            "endpoint": "https://push.example.test/subA",
                            "keys": {"p256dh": "keyA", "auth": "authA"},
                        },
                    },
                )
                self.assertEqual(sub_resp.status, 200)

                # 5. Verified SePay webhook for Client A's unique reference
                wh = await client.post(
                    "/api/webhooks/sepay/donations",
                    json={
                        "id": 77001,
                        "accountNumber": "012345678901",
                        "code": da["donation"]["payment_code"],
                        "transferType": "in",
                        "transferAmount": 20_000,
                        "referenceCode": "FT77001",
                    },
                    headers={"Authorization": "Apikey test-sepay-secret"},
                )
                self.assertEqual(wh.status, 200)
                self.assertEqual(await wh.json(), {"success": True})

                # Client A receives personal confirmation; Client B gets empty list (only global stats!)
                ca = await (await client.get("/api/donations/confirmations", headers={"X-Donation-Session-Token": da["session_token"]})).json()
                cb = await (await client.get("/api/donations/confirmations", headers={"X-Donation-Session-Token": db["session_token"]})).json()
                self.assertEqual(len(ca["confirmations"]), 1)
                self.assertEqual(ca["confirmations"][0]["amount_vnd"], 20_000)
                self.assertEqual(cb["confirmations"], [])
                self.assertEqual(len(push_calls), 1)
                self.assertEqual(push_calls[0]["origin_client_id"], "client:web_A")

                # Global MQTT published stats ONLY — NO ESP32 personal overlay for a Web donation!
                mqtt_topics = [t for t, _, _ in published]
                self.assertEqual(mqtt_topics, ["deskflow/donation/stats"])

                # 6. Now test ESP32 station A vs station B private MQTT routing
                published.clear()
                st_a = await handler.donations.ensure_esp32_session("1ce4cbafd17c")
                st_b = await handler.donations.ensure_esp32_session("aabbccddeeff")
                self.assertNotEqual(st_a.payment_code, st_b.payment_code)
                wh_esp = await client.post(
                    "/api/webhooks/sepay/donations",
                    json={
                        "id": 77002,
                        "accountNumber": "012345678901",
                        "code": st_a.payment_code,
                        "transferType": "in",
                        "transferAmount": 30_000,
                    },
                    headers={"Authorization": "Apikey test-sepay-secret"},
                )
                self.assertEqual(wh_esp.status, 200)
                esp_topics = [t for t, _, _ in published]
                self.assertIn("deskflow/donation/stats", esp_topics)
                self.assertIn("deskflow/station/1ce4cbafd17c/donation/confirmed", esp_topics)
                self.assertNotIn("deskflow/station/aabbccddeeff/donation/confirmed", esp_topics)
