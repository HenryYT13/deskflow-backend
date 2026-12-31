"""Server-authoritative donation records, VietQR EMVCo payload & SePay webhook processing.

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
import re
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

DEFAULT_STATION_DONATION_CODE = "DFDSTATION1"

# Official NAPAS 247 / VietQR 6-digit Bank Identification Numbers (BINs)
VIETQR_BANK_BINS: dict[str, str] = {
    "VIETINBANK": "970415",
    "ICB": "970415",
    "CTG": "970415",
    "VIETCOMBANK": "970436",
    "VCB": "970436",
    "MB": "970422",
    "MBBANK": "970422",
    "TECHCOMBANK": "970407",
    "TCB": "970407",
    "BIDV": "970418",
    "ACB": "970416",
    "TPBANK": "970423",
    "TPB": "970423",
    "VPBANK": "970432",
    "VPB": "970432",
    "SACOMBANK": "970403",
    "STB": "970403",
    "AGRIBANK": "970405",
    "VBA": "970405",
    "VIB": "970441",
    "SHB": "970443",
    "OCB": "970448",
    "MSB": "970426",
    "HDBANK": "970437",
    "HDB": "970437",
    "SEABANK": "970440",
    "BVBANK": "970454",
    "VIETCAPITALBANK": "970454",
    "EXIMBANK": "970431",
    "EIB": "970431",
    "LPBANK": "970449",
    "LIENVIETPOSTBANK": "970449",
    "NAMABANK": "970428",
    "CAKE": "546034",
    "UBANK": "546035",
    "TIMO": "963388",
}


def resolve_bank_bin(bank: str) -> str | None:
    """Resolve a Vietnamese bank name/short code or explicit 6-digit BIN for VietQR EMVCo."""
    override = os.getenv("SEPAY_DONATION_BANK_BIN", "").strip()
    if override.isdigit() and len(override) == 6:
        return override
    cleaned = re.sub(r"[^A-Za-z0-9]", "", (bank or "").strip()).upper()
    if not cleaned:
        return None
    if cleaned.isdigit() and len(cleaned) == 6:
        return cleaned
    return VIETQR_BANK_BINS.get(cleaned)


def _emv_tlv(tag: str, value: str) -> str:
    return f"{tag}{len(value):02d}{value}"


def crc16_ccitt_false(data: bytes) -> str:
    """Compute EMVCo CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF) as 4 uppercase hex chars."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return f"{crc:04X}"


def build_vietqr_emvco_payload(
    bank: str,
    account: str,
    memo: str,
    amount_vnd: int | None = None,
) -> str | None:
    """Build a NAPAS/VietQR EMVCo QR string.

    When amount_vnd is None, EMVCo tag 54 is omitted so donors freely enter any
    amount in their banking application.
    """
    bank_bin = resolve_bank_bin(bank)
    clean_account = (account or "").strip()
    if not bank_bin or not clean_account:
        return None

    # Keep memo clean ASCII and within EMVCo additional-data limits.
    clean_memo = re.sub(r"[^\x20-\x7E]", "", (memo or "").strip())[:62]

    beneficiary = _emv_tlv("00", bank_bin) + _emv_tlv("01", clean_account)
    merchant_info = (
        _emv_tlv("00", "A000000727")
        + _emv_tlv("01", beneficiary)
        + _emv_tlv("02", "QRIBFTTA")
    )

    parts = [
        _emv_tlv("00", "01"),  # Payload Format Indicator
        _emv_tlv("01", "11" if amount_vnd is None else "12"),  # 11 = static/reusable, 12 = dynamic
        _emv_tlv("38", merchant_info),
        _emv_tlv("53", "704"),  # VND (ISO 4217)
    ]
    if amount_vnd is not None and amount_vnd > 0:
        parts.append(_emv_tlv("54", str(int(amount_vnd))))
    parts.append(_emv_tlv("58", "VN"))
    if clean_memo:
        parts.append(_emv_tlv("62", _emv_tlv("08", clean_memo)))

    body = "".join(parts) + "6304"
    return body + crc16_ccitt_false(body.encode("ascii"))


def encode_qr_bitmap(payload: str) -> tuple[int, str]:
    """Encode an ASCII QR payload into a borderless packed 1-bit-per-module hex bitmap.

    Returns (qr_size, qr_bits_hex). Clients draw a >=4-module white quiet zone
    around the matrix for reliable scanning on ST7789 displays.
    """
    import qrcode

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=1,
        border=0,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    qr_size = len(matrix)
    buf = bytearray((qr_size * qr_size + 7) // 8)
    bit_idx = 0
    for row in matrix:
        for val in row:
            if val:
                buf[bit_idx >> 3] |= 1 << (7 - (bit_idx & 7))
            bit_idx += 1
    return qr_size, buf.hex().upper()


def get_station_donation_code() -> str:
    raw = os.getenv("SEPAY_DONATION_STATION_CODE", DEFAULT_STATION_DONATION_CODE).strip().upper()
    cleaned = re.sub(r"[^A-Z0-9]", "", raw)
    return cleaned or DEFAULT_STATION_DONATION_CODE


def build_esp32_donation_config(stats: dict[str, int] | None = None) -> dict[str, Any]:
    """Build the public non-sensitive ESP32 VietQR configuration from server env vars.

    Never includes webhook secrets, API keys, or donor information.
    """
    account = os.getenv("SEPAY_DONATION_ACCOUNT", "").strip()
    bank = os.getenv("SEPAY_DONATION_BANK", "").strip()
    memo_prefix = os.getenv("SEPAY_DONATION_MEMO_PREFIX", "").strip().upper()
    station_code = get_station_donation_code()
    reference = f"{memo_prefix} {station_code}".strip()
    completed_count = int((stats or {}).get("completed_count") or 0)
    completed_amount_vnd = int((stats or {}).get("completed_amount_vnd") or 0)

    emvco = build_vietqr_emvco_payload(bank=bank, account=account, memo=reference, amount_vnd=None)
    if not emvco:
        return {
            "configured": False,
            "bank": bank or None,
            "reference": None,
            "station_code": station_code,
            "qr_size": 0,
            "qr_bits": "",
            "completed_count": completed_count,
            "completed_amount_vnd": completed_amount_vnd,
        }

    qr_size, qr_bits = encode_qr_bitmap(emvco)
    return {
        "configured": True,
        "bank": bank,
        "reference": reference,
        "station_code": station_code,
        "qr_size": qr_size,
        "qr_bits": qr_bits,
        "completed_count": completed_count,
        "completed_amount_vnd": completed_amount_vnd,
    }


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
        station_code = get_station_donation_code()
        while True:
            candidate = f"DFD{secrets.token_hex(4).upper()}"
            if candidate != station_code and not any(record.get("payment_code") == candidate for record in existing.values()):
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

    @staticmethod
    def _matches_station_reference(code: Any, content: Any, station_code: str) -> bool:
        if isinstance(code, str) and code.strip().upper() == station_code:
            return True
        if (code is None or (isinstance(code, str) and not code.strip())) and isinstance(content, str):
            text = content.upper()
            if re.search(rf"(?<![A-Z0-9]){re.escape(station_code)}(?![A-Z0-9])", text):
                return True
        return False

    async def process_sepay_event_detailed(
        self,
        event: dict[str, Any],
        *,
        reconciliation: bool = False,
    ) -> dict[str, Any]:
        """Apply a transfer idempotently and return detailed confirmation metadata."""
        transaction_id = event.get("id")
        if reconciliation:
            valid_id = isinstance(transaction_id, str) and 0 < len(transaction_id.strip()) <= 128
        else:
            valid_id = type(transaction_id) is int and 0 < transaction_id < 2**63
        if not valid_id:
            return {"success": False, "newly_confirmed": False, "amount_vnd": None, "donation_id": None, "reason": "invalid_id"}
        event_key = f"api:{transaction_id}" if reconciliation else str(transaction_id)
        with self._locked():
            events = self._state["events"]
            existing = events.get(event_key)
            if existing is None and reconciliation:
                existing = events.get(str(transaction_id))  # legacy API-v2 records
            if existing is not None and existing["status"] != "received":
                return {
                    "success": bool(existing["success"]),
                    "newly_confirmed": False,
                    "amount_vnd": existing.get("confirmed_amount_vnd"),
                    "donation_id": existing.get("donation_id"),
                    "reason": existing.get("reason"),
                }

            now = int(time.time())
            code = event.get("code")
            content = event.get("content") or event.get("transaction_content")
            amount = event.get("amount_in" if reconciliation else "transferAmount")
            transfer_type = event.get("transfer_type" if reconciliation else "transferType")
            account = event.get("account_number" if reconciliation else "accountNumber")
            configured_account = os.getenv("SEPAY_DONATION_ACCOUNT", "").strip()
            station_code = get_station_donation_code()
            reference = event.get("reference_number" if reconciliation else "referenceCode")
            reference = reference if isinstance(reference, str) else None
            reason = None
            confirmed_donation_id: str | None = None
            confirmed_amount: int | None = None

            is_station_static = self._matches_station_reference(code, content, station_code)

            if transfer_type != "in":
                reason = "not_incoming"
            elif configured_account and account != configured_account:
                reason = "wrong_account"
            elif type(amount) is not int or not 0 < amount <= 2**53 - 1:
                reason = "invalid_amount"
            elif is_station_static:
                if not configured_account:
                    reason = "account_not_configured"
                else:
                    donation = Donation(
                        id=f"don_st_{secrets.token_urlsafe(10)}",
                        payment_code=station_code,
                        amount_vnd=amount,
                        donor_name=None,
                        message=None,
                        anonymous=True,
                        status=COMPLETED,
                        created_at=now,
                        expires_at=now,
                        completed_at=now,
                        provider_transaction_id=transaction_id,
                        provider_reference_code=reference,
                    )
                    self._state["donations"][donation.id] = asdict(donation)
                    confirmed_donation_id = donation.id
                    confirmed_amount = amount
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
                        confirmed_donation_id = donation.id
                        confirmed_amount = amount

            # Save the verdict and donation in one atomic replace. A retry can
            # finish a legacy event left in "received" by the old two-write flow.
            success = reason is None
            events[event_key] = {
                "status": "processed" if success else "unmatched",
                "success": success,
                "reason": reason,
                "received_at": now,
                "reference_code": reference,
                "donation_id": confirmed_donation_id,
                "confirmed_amount_vnd": confirmed_amount,
                "payload": event,
            }
            self._save()
            return {
                "success": success,
                "newly_confirmed": success,
                "amount_vnd": confirmed_amount,
                "donation_id": confirmed_donation_id,
                "reason": reason,
            }

    async def process_sepay_event(self, event: dict[str, Any], *, reconciliation: bool = False) -> bool:
        """Applies a transfer once. A false result is a valid unmatched verdict."""
        verdict = await self.process_sepay_event_detailed(event, reconciliation=reconciliation)
        return bool(verdict["success"])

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


def verify_sepay_api_key(authorization_header: str | None, expected_key: str | None) -> bool:
    """Validate official SePay webhook header `Authorization: Apikey <key>` in constant time."""
    if not expected_key or not authorization_header or not authorization_header.isascii():
        return False
    parts = authorization_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "apikey":
        return False
    provided = parts[1].strip()
    if not provided:
        return False
    return hmac.compare_digest(expected_key.strip(), provided)


def verify_sepay_webhook_auth(
    raw_body: bytes,
    headers: Any,
    hmac_secret: str | None,
    api_key: str | None = None,
) -> bool:
    """Authenticate an incoming SePay webhook via HMAC signature or official Apikey header."""
    sig = headers.get("X-SePay-Signature")
    ts = headers.get("X-SePay-Timestamp")
    if sig or ts:
        return verify_sepay_signature(raw_body, sig, ts, hmac_secret)
    auth_header = headers.get("Authorization")
    if auth_header:
        key_candidate = (api_key or "").strip() or (hmac_secret or "").strip()
        return verify_sepay_api_key(auth_header, key_candidate)
    return False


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
