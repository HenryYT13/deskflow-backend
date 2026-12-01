from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import tempfile
import time
import os
import unittest

from donations import COMPLETED, DonationStore, verify_sepay_signature


class DonationStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = DonationStore(f"{self.tempdir.name}/donations.json")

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
