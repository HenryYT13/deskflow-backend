"""Server-authoritative donation records and SePay webhook processing.

This module intentionally keeps payment secrets and payment-success decisions on the
server. It uses an atomically written local store because the existing backend has
no migration or shared database-model layer. A production persistence migration is
still required before high-volume use.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import time
import urllib.parse
import urllib.request
from contextlib import contextmanager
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
    amount_vnd: int | None
    donor_name: str | None
    message: str | None
    anonymous: bool
    status: str
    created_at: int
    expires_at: int
    completed_at: int | None = None
    provider_transaction_id: int | str | None = None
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

    @property
    def requires_exact_amount(self) -> bool:
        # Legacy pending records stored the requested amount here. Free-amount
        # records leave it empty until completion.
        return self.status != COMPLETED and self.amount_vnd is not None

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
        params = {
            "acc": payload["account"],
            "bank": payload["bank"],
            "des": payload["memo"],
            "template": "compact",
        }
        if payload["amount_vnd"] is not None:
            params["amount"] = payload["amount_vnd"]
        return "https://vietqr.app/img?" + urllib.parse.urlencode(params)


class DonationStore:
    def __init__(self, path: str | None = None) -> None:
        configured = path or os.getenv("DONATION_DATA_FILE", "data/donations.json")
        self.path = Path(configured)
        self._state: dict[str, Any] = {"donations": {}, "events": {}, "reconciliation": {"since_id": None}}
        self._load()

    @contextmanager
    def _locked(self):
        # Lock a stable sibling file because the data inode changes on replace.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(self.path.name + ".lock")
        with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600), "rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._load()
            yield

    def _load(self) -> None:
        if not self.path.exists():
            self._state = {"donations": {}, "events": {}, "reconciliation": {"since_id": None}}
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
            parent = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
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

    async def create(self, amount_vnd: int | None, donor_name: str | None, message: str | None, anonymous: bool) -> Donation:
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
        with self._locked():
            donation.payment_code = self._new_code(self._state["donations"])
            self._state["donations"][donation.id] = asdict(donation)
            self._save()
        return donation

    async def get(self, donation_id: str) -> Donation | None:
        with self._locked():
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
        with self._locked():
            completed = [record for record in self._state["donations"].values() if record.get("status") == COMPLETED]
            return {
                "completed_count": len(completed),
                "completed_amount_vnd": sum(int(record.get("amount_vnd") or 0) for record in completed),
            }

    async def process_sepay_event(self, event: dict[str, Any], *, reconciliation: bool = False) -> bool:
        """Applies a transfer once. A false result is a valid unmatched verdict."""
        transaction_id = event.get("id")
        if reconciliation:
            valid_id = isinstance(transaction_id, str) and 0 < len(transaction_id.strip()) <= 128
        else:
            valid_id = type(transaction_id) is int and 0 < transaction_id < 2**63
        if not valid_id:
            return False
        event_key = f"api:{transaction_id}" if reconciliation else str(transaction_id)
        with self._locked():
            events = self._state["events"]
            existing = events.get(event_key)
            if existing is None and reconciliation:
                existing = events.get(str(transaction_id))  # legacy API-v2 records
            if existing is not None and existing["status"] != "received":
                return bool(existing["success"])

            now = int(time.time())
            code = event.get("code")
            amount = event.get("amount_in" if reconciliation else "transferAmount")
            transfer_type = event.get("transfer_type" if reconciliation else "transferType")
            account = event.get("account_number" if reconciliation else "accountNumber")
            configured_account = os.getenv("SEPAY_DONATION_ACCOUNT", "").strip()
            reference = event.get("reference_number" if reconciliation else "referenceCode")
            reference = reference if isinstance(reference, str) else None
            reason = None
            if transfer_type != "in":
                reason = "not_incoming"
            elif configured_account and account != configured_account:
                reason = "wrong_account"
            elif type(amount) is not int or not 0 < amount <= 2**53 - 1:
                reason = "invalid_amount"
            elif not isinstance(code, str) or not code.strip():
                reason = "missing_code"
            else:
                match = next((record for record in self._state["donations"].values() if record.get("payment_code", "").upper() == code.upper()), None)
                if match is None:
                    reason = "unknown_code"
                else:
                    donation = self._from_data(match)
                    if not configured_account and not donation.requires_exact_amount:
                        reason = "account_not_configured"
                    elif donation.status == EXPIRED or (donation.status == PENDING and donation.expires_at <= now):
                        reason = "expired_session"
                    elif donation.status != PENDING:
                        reason = "session_not_pending"
                    elif donation.requires_exact_amount and donation.amount_vnd != amount:
                        reason = "legacy_amount_mismatch"
                    else:
                        donation.status = COMPLETED
                        donation.amount_vnd = amount
                        donation.completed_at = now
                        donation.provider_transaction_id = transaction_id
                        donation.provider_reference_code = reference
                        self._state["donations"][donation.id] = asdict(donation)

            # Save the verdict and donation in one atomic replace. A retry can
            # finish a legacy event left in "received" by the old two-write flow.
            success = reason is None
            events[event_key] = {
                "status": "processed" if success else "unmatched",
                "success": success,
                "reason": reason,
                "received_at": now,
                "reference_code": reference,
                "payload": event,
            }
            self._save()
            return success

    async def reconcile_transactions(self, transactions: list[dict[str, Any]], since_id: str | None) -> int:
        """Apply API-v2 money-in records through the same idempotent transition as webhooks."""
        matched = 0
        for transaction in transactions:
            if await self.process_sepay_event(transaction, reconciliation=True):
                matched += 1
        if since_id:
            with self._locked():
                self._state["reconciliation"]["since_id"] = since_id
                self._save()
        return matched

    async def reconciliation_cursor(self) -> str | None:
        with self._locked():
            value = self._state["reconciliation"].get("since_id")
            return value if isinstance(value, str) else None


def verify_sepay_signature(raw_body: bytes, signature: str | None, timestamp: str | None, secret: str | None) -> bool:
    if not secret or not signature or not signature.isascii() or not timestamp or not timestamp.isascii() or not timestamp.isdecimal():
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
