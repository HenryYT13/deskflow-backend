"""Server-authoritative donation records and SePay webhook processing.

This module intentionally keeps payment secrets and payment-success decisions on the
server. It uses an atomically written local store because the existing backend has
no migration or shared database-model layer. A production persistence migration is
still required before high-volume use.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


PENDING = "pending"
PROCESSING = "processing"
COMPLETED = "completed"
FAILED = "failed"
EXPIRED = "expired"
CANCELLED = "cancelled"
TERMINAL = {COMPLETED, FAILED, EXPIRED, CANCELLED}


@dataclass
class Donation:
    id: str
    payment_code: str
    amount_vnd: int
    donor_name: str | None
    message: str | None
    anonymous: bool
    status: str
    created_at: int
    expires_at: int
    completed_at: int | None = None
    provider_transaction_id: int | None = None
    provider_reference_code: str | None = None

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "payment_code": self.payment_code,
            "amount_vnd": self.amount_vnd,
            "anonymous": self.anonymous,
            "status": self.status,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "completed_at": self.completed_at,
        }

    def payment(self, backend_base_url: str) -> dict[str, Any] | None:
        if self.status != PENDING:
            return None
        account = os.getenv("SEPAY_DONATION_ACCOUNT", "").strip()
        bank = os.getenv("SEPAY_DONATION_BANK", "").strip()
        if not account or not bank:
            return None
        memo_prefix = os.getenv("SEPAY_DONATION_MEMO_PREFIX", "").strip().upper()
        memo = f"{memo_prefix} {self.payment_code}".strip()
        return {
            "bank": bank,
            "account": account,
            "account_holder": os.getenv("SEPAY_DONATION_ACCOUNT_HOLDER", "").strip() or None,
            "amount_vnd": self.amount_vnd,
            "memo": memo,
            # The client fetches the QR only from DeskFlow Backend. The backend
            # owns the provider URL and validates the returned image payload.
            "qr_image_url": f"{backend_base_url.rstrip('/')}/api/donations/{self.id}/payment-qr",
            "qr_payload": {"account": account, "bank": bank, "amount_vnd": self.amount_vnd, "memo": memo},
        }

    def vietqr_provider_url(self) -> str | None:
        payment = self.payment("https://backend.invalid")
        if payment is None:
            return None
        payload = payment["qr_payload"]
        return "https://vietqr.app/img?" + urllib.parse.urlencode({
            "acc": payload["account"],
            "bank": payload["bank"],
            "amount": payload["amount_vnd"],
            "des": payload["memo"],
            "template": "compact",
        })


class DonationStore:
    def __init__(self, path: str | None = None) -> None:
        configured = path or os.getenv("DONATION_DATA_FILE", "data/donations.json")
        self.path = Path(configured)
        self._lock = asyncio.Lock()
        self._state: dict[str, Any] = {"donations": {}, "events": {}, "reconciliation": {"since_id": None}}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        with self.path.open("r", encoding="utf-8") as source:
            data = json.load(source)
        if not isinstance(data, dict) or not isinstance(data.get("donations"), dict) or not isinstance(data.get("events"), dict):
            raise RuntimeError("Donation data is malformed")
        self._state = data
        self._state.setdefault("reconciliation", {"since_id": None})

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".donations-", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as target:
                json.dump(self._state, target, ensure_ascii=False, separators=(",", ":"))
                target.flush()
                os.fsync(target.fileno())
            os.replace(temporary, self.path)
            os.chmod(self.path, 0o600)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    @staticmethod
    def _from_data(data: dict[str, Any]) -> Donation:
        return Donation(**data)

    @staticmethod
    def _new_code(existing: dict[str, Any]) -> str:
        while True:
            candidate = f"DFD{secrets.token_hex(4).upper()}"
            if not any(record.get("payment_code") == candidate for record in existing.values()):
                return candidate

    async def create(self, amount_vnd: int, donor_name: str | None, message: str | None, anonymous: bool) -> Donation:
        now = int(time.time())
        donation = Donation(
            id=f"don_{secrets.token_urlsafe(12)}",
            payment_code="",
            amount_vnd=amount_vnd,
            donor_name=None if anonymous else donor_name,
            message=message,
            anonymous=anonymous,
            status=PENDING,
            created_at=now,
            expires_at=now + 24 * 60 * 60,
        )
        async with self._lock:
            donation.payment_code = self._new_code(self._state["donations"])
            self._state["donations"][donation.id] = asdict(donation)
            self._save()
        return donation

    async def get(self, donation_id: str) -> Donation | None:
        async with self._lock:
            data = self._state["donations"].get(donation_id)
            if not data:
                return None
            donation = self._from_data(data)
            if donation.status == PENDING and donation.expires_at <= int(time.time()):
                donation.status = EXPIRED
                self._state["donations"][donation.id] = asdict(donation)
                self._save()
            return donation

    async def list_by_ids(self, donation_ids: list[str]) -> list[Donation]:
        results: list[Donation] = []
        for donation_id in donation_ids[:50]:
            donation = await self.get(donation_id)
            if donation is not None:
                results.append(donation)
        return results

    async def statistics(self) -> dict[str, int]:
        async with self._lock:
            completed = [record for record in self._state["donations"].values() if record.get("status") == COMPLETED]
            return {
                "completed_count": len(completed),
                "completed_amount_vnd": sum(int(record.get("amount_vnd") or 0) for record in completed),
            }

    async def process_sepay_event(self, event: dict[str, Any]) -> bool:
        """Applies a transfer once. A false result is a valid unmatched verdict."""
        transaction_id = event.get("id")
        if isinstance(transaction_id, bool) or not isinstance(transaction_id, (int, str)) or not str(transaction_id).strip():
            return False
        async with self._lock:
            events = self._state["events"]
            existing = events.get(str(transaction_id))
            if existing is not None:
                return bool(existing["success"])

            # Persist the received raw provider event before deciding its verdict.
            # It is an access-restricted audit record, never an application log.
            events[str(transaction_id)] = {
                "status": "received",
                "success": False,
                "received_at": int(time.time()),
                "reference_code": event.get("referenceCode") if isinstance(event.get("referenceCode"), str) else None,
                "payload": event,
            }
            self._save()

            success = False
            code = event.get("code")
            amount = event.get("transferAmount", event.get("amount_in"))
            transfer_type = event.get("transferType", event.get("transfer_type"))
            if transfer_type == "in" and isinstance(code, str) and isinstance(amount, int) and not isinstance(amount, bool):
                match = next((record for record in self._state["donations"].values() if record.get("payment_code", "").upper() == code.upper()), None)
                if match:
                    donation = self._from_data(match)
                    if donation.status == PENDING and donation.expires_at > int(time.time()) and donation.amount_vnd == amount:
                        donation.status = PROCESSING
                        self._state["donations"][donation.id] = asdict(donation)
                        donation.status = COMPLETED
                        donation.completed_at = int(time.time())
                        donation.provider_transaction_id = transaction_id
                        reference = event.get("referenceCode", event.get("reference_number"))
                        donation.provider_reference_code = reference if isinstance(reference, str) else None
                        self._state["donations"][donation.id] = asdict(donation)
                        success = True

            events[str(transaction_id)]["success"] = success
            events[str(transaction_id)]["status"] = "processed" if success else "unmatched"
            self._save()
            return success

    async def reconcile_transactions(self, transactions: list[dict[str, Any]], since_id: str | None) -> int:
        """Apply API-v2 money-in records through the same idempotent transition as webhooks."""
        matched = 0
        for transaction in transactions:
            if await self.process_sepay_event(transaction):
                matched += 1
        if since_id:
            async with self._lock:
                self._state["reconciliation"]["since_id"] = since_id
                self._save()
        return matched

    async def reconciliation_cursor(self) -> str | None:
        async with self._lock:
            value = self._state["reconciliation"].get("since_id")
            return value if isinstance(value, str) else None


def verify_sepay_signature(raw_body: bytes, signature: str | None, timestamp: str | None, secret: str | None) -> bool:
    if not secret or not signature or not timestamp:
        return False
    try:
        signed_at = int(timestamp)
    except (TypeError, ValueError):
        return False
    if abs(int(time.time()) - signed_at) > 300:
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), timestamp.encode("ascii") + b"." + raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def fetch_vietqr_image(provider_url: str) -> tuple[bytes, str]:
    """Fetch a provider QR image server-side; never expose the provider URL to clients."""
    request = urllib.request.Request(provider_url, headers={"Accept": "image/png,image/*;q=0.8", "User-Agent": "DeskFlow-Donation/1.0"})
    with urllib.request.urlopen(request, timeout=10) as response:
        content_type = response.headers.get_content_type()
        body = response.read(1_000_001)
    if not content_type.startswith("image/") or not body or len(body) > 1_000_000:
        raise ValueError("invalid_provider_qr_image")
    return body, content_type


async def fetch_sepay_transactions(since_id: str | None = None) -> tuple[list[dict[str, Any]], str | None]:
    """Read SePay API v2 transactions for reconciliation; credentials stay server-side."""
    api_key = os.getenv("SEPAY_DONATION_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("sepay_reconciliation_not_configured")
    base_url = os.getenv("SEPAY_DONATION_API_BASE_URL", "https://userapi.sepay.vn/v2").rstrip("/")
    params: dict[str, Any] = {"transfer_type": "in", "transaction_date_sort": "asc", "per_page": 100}
    if since_id:
        params["since_id"] = since_id
    url = f"{base_url}/transactions?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json", "User-Agent": "DeskFlow-Donation/1.0"})
    def fetch() -> dict[str, Any]:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read().decode("utf-8"))
    data = await asyncio.to_thread(fetch)
    transactions = data.get("data") if isinstance(data, dict) else None
    if not isinstance(transactions, list) or not all(isinstance(item, dict) for item in transactions):
        raise RuntimeError("invalid_sepay_reconciliation_response")
    next_cursor = str(transactions[-1].get("id")) if transactions and transactions[-1].get("id") else since_id
    return transactions, next_cursor
