from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import tempfile
import time
import os
import unittest
from unittest.mock import patch

from donations import (
    COMPLETED,
    DonationStore,
    build_esp32_donation_config,
    build_vietqr_emvco_payload,
    crc16_ccitt_false,
    encode_qr_bitmap,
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

    async def test_free_amount_and_distinct_codes_for_equal_transfers(self) -> None:
        with patch.dict(os.environ, {"SEPAY_DONATION_ACCOUNT": "test-account", "SEPAY_DONATION_BANK": "VCB"}):
            for transaction_id, amount in enumerate((1_000, 20_000, 500_000, 20_000), 100):
                donation = await self.store.create(None, None, None, True)
                self.assertIsNone(donation.public()["amount_vnd"])
                self.assertNotIn("amount=", donation.vietqr_provider_url())
                event = {"id": transaction_id, "code": donation.payment_code, "transferAmount": amount,
                         "transferType": "in", "accountNumber": "test-account"}
                other = DonationStore(str(self.store.path))
                results = await asyncio.gather(*(
                    asyncio.to_thread(asyncio.run, store.process_sepay_event(event))
                    for store in (self.store, other)
                ))
                self.assertEqual(results, [True, True])
                self.assertFalse(await other.process_sepay_event({**event, "id": transaction_id + 100}))
                saved = await DonationStore(str(self.store.path)).get(donation.id)
                self.assertEqual((saved.status, saved.amount_vnd, saved.provider_transaction_id),
                                 (COMPLETED, amount, transaction_id))
            self.assertEqual(await self.store.statistics(), {"completed_count": 4, "completed_amount_vnd": 541_000})

    async def test_unmatched_events_record_reason_and_repeat_verdict(self) -> None:
        with patch.dict(os.environ, {"SEPAY_DONATION_ACCOUNT": "test-account"}):
            donation = await self.store.create(None, None, None, True)
            event = {"code": donation.payment_code, "transferAmount": 50_000,
                     "transferType": "in", "accountNumber": "test-account"}
            cases = [
                ({"transferType": "out"}, "not_incoming"),
                ({"accountNumber": "other"}, "wrong_account"),
                ({"transferAmount": True}, "invalid_amount"),
                ({"transferAmount": 0}, "invalid_amount"),
                ({"transferAmount": 1.5}, "invalid_amount"),
                ({"code": None, "content": donation.payment_code}, "missing_code"),
                ({"code": "DFDUNKNOWN"}, "unknown_code"),
            ]
            for event_id, (changes, reason) in enumerate(cases, 1):
                self.assertFalse(await self.store.process_sepay_event({**event, **changes, "id": event_id}))
                self.assertFalse(await self.store.process_sepay_event({**event, "id": event_id}))
                self.assertEqual(self.store._state["events"][str(event_id)]["reason"], reason)
            with patch("donations.time.time", return_value=donation.expires_at):
                self.assertFalse(await self.store.process_sepay_event({**event, "id": 20}))
                self.assertEqual((await self.store.get(donation.id)).status, "expired")
                self.assertFalse(await self.store.process_sepay_event({**event, "id": 21}))
            self.assertEqual(self.store._state["events"]["20"]["reason"], "expired_session")
            self.assertEqual(self.store._state["events"]["21"]["reason"], "expired_session")

    async def asyncTearDown(self) -> None:
        self.tempdir.cleanup()

    async def test_exact_matching_event_completes_once(self) -> None:
        donation = await self.store.create(50_000, "Donor", "Thanks", False)
        event = {
            "id": 7,
            "transferType": "in",
            "code": donation.payment_code,
            "transferAmount": donation.amount_vnd,
            "referenceCode": "test-reference",
        }

        self.assertTrue(await self.store.process_sepay_event(event))
        self.assertTrue(await self.store.process_sepay_event(event))
        self.assertEqual((await self.store.get(donation.id)).status, COMPLETED)

    async def test_wrong_amount_is_not_paid(self) -> None:
        donation = await self.store.create(50_000, None, None, True)
        event = {"id": 8, "transferType": "in", "code": donation.payment_code, "transferAmount": 49_999}

        self.assertFalse(await self.store.process_sepay_event(event))
        self.assertEqual((await self.store.get(donation.id)).status, "pending")

    async def test_payment_instructions_are_server_generated(self) -> None:
        old_account = os.environ.get("SEPAY_DONATION_ACCOUNT")
        old_bank = os.environ.get("SEPAY_DONATION_BANK")
        os.environ["SEPAY_DONATION_ACCOUNT"] = "0123456789"
        os.environ["SEPAY_DONATION_BANK"] = "VCB"
        try:
            donation = await self.store.create(50_000, None, None, True)
            payment = donation.payment("https://api.example.test")
            self.assertEqual(payment["amount_vnd"], 50_000)
            self.assertIn(donation.payment_code, payment["memo"])
            self.assertEqual(payment["qr_image_url"], f"https://api.example.test/api/donations/{donation.id}/payment-qr")
            self.assertIn("vietqr.app/img?", donation.vietqr_provider_url())
        finally:
            if old_account is None:
                os.environ.pop("SEPAY_DONATION_ACCOUNT", None)
            else:
                os.environ["SEPAY_DONATION_ACCOUNT"] = old_account
            if old_bank is None:
                os.environ.pop("SEPAY_DONATION_BANK", None)
            else:
                os.environ["SEPAY_DONATION_BANK"] = old_bank

    async def test_history_and_statistics_only_expose_public_status(self) -> None:
        first = await self.store.create(10_000, "Hidden Name", "Private message", True)
        second = await self.store.create(20_000, "Visible Name", "Private message", False)
        await self.store.process_sepay_event({"id": 9, "transferType": "in", "code": first.payment_code, "transferAmount": 10_000})
        public = first.public()
        self.assertNotIn("donor_name", public)
        self.assertNotIn("message", public)
        self.assertEqual(len(await self.store.list_by_ids([first.id, second.id])), 2)
        self.assertEqual(await self.store.statistics(), {"completed_count": 1, "completed_amount_vnd": 10_000})

    async def test_reconciliation_uses_the_same_exact_match_transition(self) -> None:
        donation = await self.store.create(30_000, None, None, True)
        matched = await self.store.reconcile_transactions([{
            "id": "api-transaction-id",
            "transfer_type": "in",
            "code": donation.payment_code,
            "amount_in": 30_000,
            "reference_number": "bank-reference",
        }], "api-transaction-id")
        self.assertEqual(matched, 1)
        self.assertEqual((await self.store.get(donation.id)).status, COMPLETED)
        self.assertEqual(await self.store.reconciliation_cursor(), "api-transaction-id")

    def test_webhook_signature_requires_secret_and_fresh_timestamp(self) -> None:
        raw = json.dumps({"id": 7}, separators=(",", ":")).encode()
        timestamp = str(int(time.time()))
        secret = "test-secret"
        signature = "sha256=" + hmac.new(
            secret.encode(), timestamp.encode() + b"." + raw, hashlib.sha256
        ).hexdigest()

        self.assertTrue(verify_sepay_signature(raw, signature, timestamp, secret))
        self.assertFalse(verify_sepay_signature(raw, signature, timestamp, ""))
        self.assertFalse(verify_sepay_signature(raw, signature, "0", secret))
        self.assertFalse(verify_sepay_signature(raw + b" ", signature, timestamp, secret))
        self.assertFalse(verify_sepay_signature(raw, "sha256=❌", timestamp, secret))

    def test_vietqr_emvco_omits_amount_and_has_valid_crc16(self) -> None:
        payload = build_vietqr_emvco_payload("VietinBank", "102888932897", "SEVQR TKPDFP DFDSTATION1", amount_vnd=None)
        self.assertIsNotNone(payload)
        assert payload is not None
        self.assertTrue(payload.startswith("000201010211"))
        self.assertIn("A000000727", payload)
        self.assertIn("970415", payload)
        self.assertIn("102888932897", payload)
        self.assertIn("QRIBFTTA", payload)
        self.assertIn("5303704", payload)
        self.assertIn("5802VN", payload)
        self.assertIn("SEVQR TKPDFP DFDSTATION1", payload)
        # Parse top-level EMVCo TLV tags and verify tag 54 (amount) is absent and CRC matches.
        idx = 0
        tags: dict[str, str] = {}
        while idx < len(payload):
            tag = payload[idx : idx + 2]
            length = int(payload[idx + 2 : idx + 4])
            val = payload[idx + 4 : idx + 4 + length]
            tags[tag] = val
            idx += 4 + length
        self.assertNotIn("54", tags)
        self.assertEqual(tags["01"], "11")
        self.assertEqual(tags["53"], "704")
        self.assertEqual(tags["58"], "VN")
        self.assertEqual(tags["63"], crc16_ccitt_false(payload[:-4].encode("ascii")))
        self.assertEqual(resolve_bank_bin("VietinBank"), "970415")
        self.assertEqual(resolve_bank_bin("VCB"), "970436")

    def test_esp32_donation_config_qr_bitmap_and_unconfigured_state(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            unconfigured = build_esp32_donation_config({"completed_count": 2, "completed_amount_vnd": 75_000})
            self.assertFalse(unconfigured["configured"])
            self.assertEqual(unconfigured["qr_size"], 0)
            self.assertEqual(unconfigured["qr_bits"], "")
            self.assertEqual(unconfigured["completed_count"], 2)

        with patch.dict(
            os.environ,
            {
                "SEPAY_DONATION_BANK": "VietinBank",
                "SEPAY_DONATION_ACCOUNT": "012345678901",
                "SEPAY_DONATION_MEMO_PREFIX": "SEVQR TKPDFP",
                "SEPAY_DONATION_STATION_CODE": "DFDSTATION1",
                "SEPAY_DONATION_WEBHOOK_SECRET": "super-secret-do-not-leak",
            },
            clear=True,
        ):
            cfg = build_esp32_donation_config({"completed_count": 5, "completed_amount_vnd": 250_000})
            self.assertTrue(cfg["configured"])
            self.assertEqual(cfg["bank"], "VietinBank")
            self.assertEqual(cfg["reference"], "SEVQR TKPDFP DFDSTATION1")
            self.assertGreaterEqual(cfg["qr_size"], 29)
            self.assertLessEqual(cfg["qr_size"], 49)
            expected_hex_len = ((cfg["qr_size"] * cfg["qr_size"] + 7) // 8) * 2
            self.assertEqual(len(cfg["qr_bits"]), expected_hex_len)
            serialized = json.dumps(cfg)
            self.assertNotIn("super-secret-do-not-leak", serialized)
            # Verify ST7789 scaling + 4-module quiet zone fits inside 240px width
            cell = max(2, min(5, 224 // (cfg["qr_size"] + 8)))
            total_px = (cfg["qr_size"] + 8) * cell
            self.assertGreaterEqual(cell, 3)
            self.assertLessEqual(total_px, 240)

    def test_sepay_apikey_and_dual_webhook_auth(self) -> None:
        raw = b'{"id":101}'
        self.assertTrue(verify_sepay_api_key("Apikey my-key-123", "my-key-123"))
        self.assertTrue(verify_sepay_api_key("apikey my-key-123", "my-key-123"))
        self.assertFalse(verify_sepay_api_key("Bearer my-key-123", "my-key-123"))
        self.assertFalse(verify_sepay_api_key("Apikey wrong", "my-key-123"))
        self.assertFalse(verify_sepay_api_key("Apikey my-key-123", ""))

        self.assertTrue(verify_sepay_webhook_auth(raw, {"Authorization": "Apikey secret-xyz"}, "secret-xyz"))
        self.assertTrue(verify_sepay_webhook_auth(raw, {"Authorization": "Apikey api-only"}, "hmac-only", "api-only"))
        self.assertFalse(verify_sepay_webhook_auth(raw, {"Authorization": "Apikey wrong"}, "secret-xyz"))
        self.assertFalse(verify_sepay_webhook_auth(raw, {}, "secret-xyz"))

    async def test_esp32_station_static_reference_arbitrary_amounts_idempotency_and_unrelated(self) -> None:
        env = {
            "SEPAY_DONATION_ACCOUNT": "012345678901",
            "SEPAY_DONATION_BANK": "VietinBank",
            "SEPAY_DONATION_MEMO_PREFIX": "SEVQR TKPDFP",
            "SEPAY_DONATION_STATION_CODE": "DFDSTATION1",
        }
        with patch.dict(os.environ, env, clear=True):
            # 1) Incoming transfer matched via SePay parsed `code`
            v1 = await self.store.process_sepay_event_detailed({
                "id": 9001,
                "gateway": "VietinBank",
                "accountNumber": "012345678901",
                "code": "DFDSTATION1",
                "content": "SEVQR TKPDFP DFDSTATION1",
                "transferType": "in",
                "transferAmount": 15_000,
                "referenceCode": "FT260101001",
            })
            self.assertTrue(v1["success"])
            self.assertTrue(v1["newly_confirmed"])
            self.assertEqual(v1["amount_vnd"], 15_000)

            # 2) Duplicate webhook delivery for id=9001 must NOT double-count or re-notify
            v1_dup = await self.store.process_sepay_event_detailed({
                "id": 9001,
                "gateway": "VietinBank",
                "accountNumber": "012345678901",
                "code": "DFDSTATION1",
                "content": "SEVQR TKPDFP DFDSTATION1",
                "transferType": "in",
                "transferAmount": 15_000,
                "referenceCode": "FT260101001",
            })
            self.assertTrue(v1_dup["success"])
            self.assertFalse(v1_dup["newly_confirmed"])

            # 3) Second donor with a different arbitrary amount and code=None (matched via content token)
            v2 = await self.store.process_sepay_event_detailed({
                "id": 9002,
                "gateway": "VietinBank",
                "accountNumber": "012345678901",
                "code": None,
                "content": "NGUYEN VAN A chuyen tien SEVQR TKPDFP DFDSTATION1",
                "transferType": "in",
                "transferAmount": 123_456,
                "referenceCode": "FT260101002",
            })
            self.assertTrue(v2["success"])
            self.assertTrue(v2["newly_confirmed"])
            self.assertEqual(v2["amount_vnd"], 123_456)

            # 4) Unrelated incoming bank transfers must NOT be classified as donations
            for bad_id, bad_event in (
                (9003, {"accountNumber": "012345678901", "code": None, "content": "CHUYEN TIEN AN TRUA", "transferType": "in", "transferAmount": 50_000}),
                (9004, {"accountNumber": "012345678901", "code": "DFDOTHER999", "content": "DFDOTHER999", "transferType": "in", "transferAmount": 50_000}),
                (9005, {"accountNumber": "999999999999", "code": "DFDSTATION1", "content": "DFDSTATION1", "transferType": "in", "transferAmount": 50_000}),
                (9006, {"accountNumber": "012345678901", "code": "DFDSTATION1", "content": "DFDSTATION1", "transferType": "out", "transferAmount": 50_000}),
            ):
                bad = await self.store.process_sepay_event_detailed({"id": bad_id, **bad_event})
                self.assertFalse(bad["success"])
                self.assertFalse(bad["newly_confirmed"])

            # 5) Verify totals & privacy (anonymous=True, no donor PII in public record)
            stats = await self.store.statistics()
            self.assertEqual(stats, {"completed_count": 2, "completed_amount_vnd": 138_456})
            rec = await self.store.get(v2["donation_id"])
            assert rec is not None
            self.assertTrue(rec.anonymous)
            self.assertIsNone(rec.donor_name)
            self.assertNotIn("donor_name", rec.public())


class DonationMqttAndWebhookRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_webhook_publishes_mqtt_only_on_new_confirmation_and_keeps_privacy(self) -> None:
        from aiohttp.test_utils import TestClient, TestServer
        from aiohttp import web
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

        class _DummyAuth:
            pass

        env = {
            "DONATION_DATA_FILE": f"{tempdir.name}/donations.json",
            "SEPAY_DONATION_ACCOUNT": "102888932897",
            "SEPAY_DONATION_BANK": "VietinBank",
            "SEPAY_DONATION_MEMO_PREFIX": "SEVQR TKPDFP",
            "SEPAY_DONATION_STATION_CODE": "DFDSTATION1",
            "SEPAY_DONATION_WEBHOOK_SECRET": "test-sepay-key-secret",
        }
        with patch.dict(os.environ, env, clear=True):
            handler = AppApiHandler(auth=_DummyAuth())  # type: ignore[arg-type]
            app = web.Application()
            app.router.add_get("/api/donations/esp32-config", handler.handle_donation_esp32_config)
            app.router.add_get("/api/donations/statistics", handler.handle_donation_statistics)
            app.router.add_post("/api/webhooks/sepay/donations", handler.handle_donation_sepay_webhook)

            async with TestClient(TestServer(app)) as client:
                # 1) ESP32 config endpoint returns public VietQR without secrets
                cfg_resp = await client.get("/api/donations/esp32-config")
                self.assertEqual(cfg_resp.status, 200)
                cfg = await cfg_resp.json()
                self.assertTrue(cfg["configured"])
                self.assertEqual(cfg["bank"], "VietinBank")
                self.assertEqual(cfg["reference"], "SEVQR TKPDFP DFDSTATION1")
                self.assertGreater(cfg["qr_size"], 25)
                self.assertNotIn("test-sepay-key-secret", json.dumps(cfg))

                # 2) Unauthenticated webhook -> 401 and zero MQTT publishes
                unauth = await client.post("/api/webhooks/sepay/donations", json={"id": 1})
                self.assertEqual(unauth.status, 401)
                self.assertEqual(published, [])

                # 3) Official SePay Apikey webhook for arbitrary-amount ESP32 donation -> 200 + MQTT broadcast
                payload = {
                    "id": 55501,
                    "gateway": "VietinBank",
                    "accountNumber": "102888932897",
                    "code": "DFDSTATION1",
                    "content": "NGUYEN VAN A SEVQR TKPDFP DFDSTATION1",
                    "description": "NGUYEN VAN A",
                    "transferType": "in",
                    "transferAmount": 35_000,
                    "referenceCode": "FT260101555",
                }
                ok_resp = await client.post(
                    "/api/webhooks/sepay/donations",
                    json=payload,
                    headers={"Authorization": "Apikey test-sepay-key-secret"},
                )
                self.assertEqual(ok_resp.status, 200)
                self.assertEqual(await ok_resp.json(), {"success": True})
                topics = [t for t, _, _ in published]
                self.assertIn("deskflow/donation/stats", topics)
                self.assertIn("deskflow/donation/config", topics)
                self.assertIn("deskflow/donation/confirmed", topics)
                confirmed_msg = next(msg for t, msg, _ in published if t == "deskflow/donation/confirmed")
                self.assertEqual(confirmed_msg["amount_vnd"], 35_000)
                self.assertEqual(confirmed_msg["completed_count"], 1)
                self.assertEqual(confirmed_msg["completed_amount_vnd"], 35_000)
                self.assertNotIn("NGUYEN VAN A", json.dumps(published))
                self.assertNotIn("test-sepay-key-secret", json.dumps(published))

                # 4) Duplicate webhook delivery must NOT republish MQTT confirmation
                published.clear()
                dup_resp = await client.post(
                    "/api/webhooks/sepay/donations",
                    json=payload,
                    headers={"Authorization": "Apikey test-sepay-key-secret"},
                )
                self.assertEqual(dup_resp.status, 200)
                self.assertEqual(await dup_resp.json(), {"success": True})
                self.assertEqual(published, [])

                # 5) Unrelated bank transfer must return success=False and NOT publish MQTT
                unrelated = await client.post(
                    "/api/webhooks/sepay/donations",
                    json={**payload, "id": 55502, "code": None, "content": "THANH TOAN TIEN DIEN"},
                    headers={"Authorization": "Apikey test-sepay-key-secret"},
                )
                self.assertEqual(unrelated.status, 200)
                self.assertEqual(await unrelated.json(), {"success": False})
                self.assertEqual(published, [])

                # 6) Statistics endpoint reflects exact single confirmed donation
                stats_resp = await client.get("/api/donations/statistics")
                self.assertEqual(await stats_resp.json(), {
                    "success": True,
                    "statistics": {"completed_count": 1, "completed_amount_vnd": 35_000},
                })
