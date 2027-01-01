"""Server-authoritative donation records, local VietQR PNG/EMVCo & SePay webhook processing.

This module keeps all payment configuration, reference uniqueness, VietQR generation,
and SePay confirmation logic exclusively on DeskFlow Backend.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import hmac
import io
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

# Backward-compatibility legacy code for already-cached v4.0.5 ESP32 QRs only.
LEGACY_STATION_DONATION_CODE = "DFDSTATION1"
# Unambiguous uppercase alphanumeric alphabet (matches SePay DFD[A-Z0-9]{8} rule)
REFERENCE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
REFERENCE_TOKEN_RE = re.compile(r"(?<![A-Z0-9])(DFD[A-Z0-9]{8})(?![A-Z0-9])")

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


def hash_session_token(token: str | None) -> str | None:
    if not token or not isinstance(token, str) or not token.strip():
        return None
    return hashlib.sha256(token.strip().encode("utf-8")).hexdigest()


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
    """Build a canonical NAPAS/VietQR EMVCo QR string.

    When amount_vnd is None, EMVCo Tag 54 is strictly omitted so donors freely
    enter any desired amount inside their banking application.
    """
    bank_bin = resolve_bank_bin(bank)
    clean_account = (account or "").strip()
    if not bank_bin or not clean_account:
        return None

    clean_memo = re.sub(r"[^\x20-\x7E]", "", (memo or "").strip())[:62]

    beneficiary = _emv_tlv("00", bank_bin) + _emv_tlv("01", clean_account)
    merchant_info = (
        _emv_tlv("00", "A000000727")
        + _emv_tlv("01", beneficiary)
        + _emv_tlv("02", "QRIBFTTA")
    )

    parts = [
        _emv_tlv("00", "01"),  # Payload Format Indicator
        _emv_tlv("01", "11" if amount_vnd is None else "12"),  # 11 = reusable/free-amount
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
    """Encode a canonical VietQR payload into a borderless packed 1-bit-per-module hex bitmap.

    ESP32 draws an exact integer-scaled pure black-on-white matrix with a >=4-module quiet zone.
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


def render_vietqr_png(payload: str, *, box_size: int = 12, border: int = 4) -> bytes:
    """Render a high-resolution, pure black-on-white PNG directly on DeskFlow Backend.

    Guarantees integer module scaling (box_size >= 10) and >= 4-module quiet zone
    with zero external provider dependency.
    """
    import qrcode

    safe_box = max(8, int(box_size))
    safe_border = max(4, int(border))
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=safe_box,
        border=safe_border,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()


def get_legacy_station_donation_code() -> str:
    raw = os.getenv("SEPAY_DONATION_STATION_CODE", LEGACY_STATION_DONATION_CODE).strip().upper()
    cleaned = re.sub(r"[^A-Z0-9]", "", raw)
    return cleaned or LEGACY_STATION_DONATION_CODE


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
    origin_client_id: str | None = None
    origin_platform: str | None = None
    session_token_hash: str | None = None
    confirmed_count: int = 0
    confirmed_total_vnd: int = 0
    fixed_amount_vnd: int | None = None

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
            "confirmed_count": self.confirmed_count,
            "confirmed_total_vnd": self.confirmed_total_vnd,
        }

    @property
    def requires_exact_amount(self) -> bool:
        if self.fixed_amount_vnd is not None:
            return True
        # Legacy pending records stored a requested fixed amount in amount_vnd
        # without fixed_amount_vnd set.
        return self.status != COMPLETED and self.amount_vnd is not None

    def transfer_reference(self) -> str:
        memo_prefix = os.getenv("SEPAY_DONATION_MEMO_PREFIX", "").strip().upper()
        return f"{memo_prefix} {self.payment_code}".strip()

    def emvco_payload(self) -> str | None:
        account = os.getenv("SEPAY_DONATION_ACCOUNT", "").strip()
        bank = os.getenv("SEPAY_DONATION_BANK", "").strip()
        if not account or not bank:
            return None
        fixed_amt = self.fixed_amount_vnd if self.fixed_amount_vnd is not None else (
            self.amount_vnd if self.requires_exact_amount else None
        )
        return build_vietqr_emvco_payload(
            bank=bank,
            account=account,
            memo=self.transfer_reference(),
            amount_vnd=fixed_amt,
        )

    def payment(self, backend_base_url: str) -> dict[str, Any] | None:
        # Legacy fixed-amount sessions only emit payment instructions while pending.
        # Free-amount reusable sessions keep valid payment instructions even after
        # a transfer completes so saved/displayed QRs remain clear and downloadable.
        if self.requires_exact_amount and self.status != PENDING:
            return None
        account = os.getenv("SEPAY_DONATION_ACCOUNT", "").strip()
        bank = os.getenv("SEPAY_DONATION_BANK", "").strip()
        if not account or not bank:
            return None
        if resolve_bank_bin(bank) is None:
            return None
        memo = self.transfer_reference()
        base = backend_base_url.rstrip("/")
        qr_url = f"{base}/api/donations/{self.id}/payment-qr"
        return {
            "bank": bank,
            "account": account,
            "account_holder": os.getenv("SEPAY_DONATION_ACCOUNT_HOLDER", "").strip() or None,
            "amount_vnd": self.fixed_amount_vnd if self.requires_exact_amount else None,
            "memo": memo,
            "reference": memo,
            "qr_image_url": qr_url,
            "qr_download_url": f"{qr_url}?download=1",
            "qr_payload": {
                "account": account,
                "bank": bank,
                "amount_vnd": self.fixed_amount_vnd if self.requires_exact_amount else None,
                "memo": memo,
            },
        }

    def esp32_payload(self, stats: dict[str, int] | None = None) -> dict[str, Any]:
        """Build the public non-sensitive ESP32 VietQR bitmap payload from this unique session."""
        bank = os.getenv("SEPAY_DONATION_BANK", "").strip()
        completed_count = int((stats or {}).get("completed_count") or 0)
        completed_amount_vnd = int((stats or {}).get("completed_amount_vnd") or 0)
        emvco = self.emvco_payload()
        if not emvco:
            return {
                "configured": False,
                "donation_id": self.id,
                "payment_code": self.payment_code,
                "bank": bank or None,
                "reference": None,
                "qr_size": 0,
                "qr_bits": "",
                "completed_count": completed_count,
                "completed_amount_vnd": completed_amount_vnd,
            }
        qr_size, qr_bits = encode_qr_bitmap(emvco)
        return {
            "configured": True,
            "donation_id": self.id,
            "payment_code": self.payment_code,
            "bank": bank,
            "reference": self.transfer_reference(),
            "qr_size": qr_size,
            "qr_bits": qr_bits,
            "completed_count": completed_count,
            "completed_amount_vnd": completed_amount_vnd,
        }


class DonationStore:
    def __init__(self, path: str | None = None) -> None:
        configured = path or os.getenv("DONATION_DATA_FILE", "data/donations.json")
        self.path = Path(configured)
        self._state: dict[str, Any] = {
            "donations": {},
            "events": {},
            "confirmations": {},
            "reconciliation": {"since_id": None},
        }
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
            self._state = {
                "donations": {},
                "events": {},
                "confirmations": {},
                "reconciliation": {"since_id": None},
            }
            return
        with self.path.open("r", encoding="utf-8") as source:
            data = json.load(source)
        if not isinstance(data, dict) or not isinstance(data.get("donations"), dict) or not isinstance(data.get("events"), dict):
            raise RuntimeError("Donation data is malformed")
        self._state = data
        self._state.setdefault("confirmations", {})
        self._state.setdefault("reconciliation", {"since_id": None})

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".donations-", dir=str(self.path.parent))
        try:
            os.chmod(temporary, 0o600)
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
        known = {
            "id", "payment_code", "amount_vnd", "donor_name", "message",
            "anonymous", "status", "created_at", "expires_at", "completed_at",
            "provider_transaction_id", "provider_reference_code",
            "origin_client_id", "origin_platform", "session_token_hash",
            "confirmed_count", "confirmed_total_vnd", "fixed_amount_vnd",
        }
        filtered = {k: v for k, v in data.items() if k in known}
        return Donation(**filtered)

    @staticmethod
    def _new_code(existing: dict[str, Any]) -> str:
        legacy_code = get_legacy_station_donation_code()
        used = {str(record.get("payment_code") or "").upper() for record in existing.values()}
        used.add(legacy_code)
        while True:
            suffix = "".join(secrets.choice(REFERENCE_ALPHABET) for _ in range(8))
            candidate = f"DFD{suffix}"
            if candidate not in used:
                return candidate

    async def create(
        self,
        amount_vnd: int | None,
        donor_name: str | None = None,
        message: str | None = None,
        anonymous: bool = True,
        *,
        origin_client_id: str | None = None,
        origin_platform: str | None = None,
        session_token: str | None = None,
    ) -> Donation:
        donation, _ = await self.create_with_token(
            amount_vnd=amount_vnd,
            donor_name=donor_name,
            message=message,
            anonymous=anonymous,
            origin_client_id=origin_client_id,
            origin_platform=origin_platform,
            existing_session_token=session_token,
            reuse_active=False,
        )
        return donation

    async def create_with_token(
        self,
        *,
        amount_vnd: int | None = None,
        donor_name: str | None = None,
        message: str | None = None,
        anonymous: bool = True,
        origin_client_id: str | None = None,
        origin_platform: str | None = None,
        existing_session_token: str | None = None,
        reuse_active: bool = False,
    ) -> tuple[Donation, str | None]:
        """Create a unique donation session or reuse an active free-amount session for the same client."""
        now = int(time.time())
        clean_client = (origin_client_id or "").strip()[:128] or None
        clean_platform = (origin_platform or "").strip()[:32] or None
        provided_hash = hash_session_token(existing_session_token)

        with self._locked():
            if reuse_active and amount_vnd is None and (clean_client or provided_hash):
                candidates = []
                for raw in self._state["donations"].values():
                    d = self._from_data(raw)
                    if d.requires_exact_amount:
                        continue
                    if d.status in (FAILED, CANCELLED):
                        continue
                    if d.expires_at <= now:
                        continue
                    if provided_hash and d.session_token_hash == provided_hash:
                        candidates.append(d)
                    elif clean_client and d.origin_client_id == clean_client and (
                        provided_hash is None or d.session_token_hash == provided_hash
                    ):
                        candidates.append(d)
                if candidates:
                    candidates.sort(key=lambda item: item.created_at, reverse=True)
                    chosen = candidates[0]
                    # Reuse the exact same reference; if caller did not yet hold a token
                    # for a trusted station/device session, return None (no rotation).
                    return chosen, existing_session_token

            issued_token = existing_session_token.strip() if (existing_session_token and existing_session_token.strip()) else secrets.token_urlsafe(24)
            token_hash = hash_session_token(issued_token)
            donation = Donation(
                id=f"don_{secrets.token_urlsafe(12)}",
                payment_code=self._new_code(self._state["donations"]),
                amount_vnd=amount_vnd,
                donor_name=None if anonymous else donor_name,
                message=message,
                anonymous=anonymous,
                status=PENDING,
                created_at=now,
                expires_at=now + 30 * 24 * 60 * 60 if amount_vnd is None else now + 24 * 60 * 60,
                origin_client_id=clean_client,
                origin_platform=clean_platform,
                session_token_hash=token_hash,
                confirmed_count=0,
                confirmed_total_vnd=0,
                fixed_amount_vnd=amount_vnd,
            )
            self._state["donations"][donation.id] = asdict(donation)
            self._save()
            return donation, issued_token

    async def ensure_esp32_session(self, station_id: str, *, refresh: bool = False) -> Donation:
        """Return an active unique random session for an ESP32 station, or create a new one on refresh."""
        clean_id = re.sub(r"[^A-Za-z0-9_-]", "", (station_id or "").strip().lower())[:64]
        if not clean_id:
            clean_id = "default"
        origin_id = f"esp32:{clean_id}"
        donation, _ = await self.create_with_token(
            amount_vnd=None,
            anonymous=True,
            origin_client_id=origin_id,
            origin_platform="esp32",
            reuse_active=not refresh,
        )
        return donation

    async def get(self, donation_id: str) -> Donation | None:
        with self._locked():
            data = self._state["donations"].get(donation_id)
            if not data:
                return None
            donation = self._from_data(data)
            if donation.requires_exact_amount and donation.status == PENDING and donation.expires_at <= int(time.time()):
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
            confirmations = list(self._state.get("confirmations", {}).values())
            confirmed_donation_ids = {str(c.get("donation_id")) for c in confirmations}
            legacy_completed = [
                record
                for record in self._state["donations"].values()
                if record.get("status") == COMPLETED and str(record.get("id")) not in confirmed_donation_ids
            ]
            total_count = len(confirmations) + len(legacy_completed)
            total_amount = sum(int(c.get("amount_vnd") or 0) for c in confirmations) + sum(
                int(r.get("amount_vnd") or 0) for r in legacy_completed
            )
            return {
                "completed_count": total_count,
                "completed_amount_vnd": total_amount,
            }

    async def list_confirmations_for_owner(
        self,
        *,
        origin_client_id: str | None = None,
        session_token: str | None = None,
        since: int = 0,
        after_confirmation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return private verified confirmations strictly owned by the caller."""
        token_hash = hash_session_token(session_token)
        clean_client = (origin_client_id or "").strip() or None
        if not token_hash and not clean_client:
            return []
        with self._locked():
            matched: list[dict[str, Any]] = []
            for conf in self._state.get("confirmations", {}).values():
                owner_match = False
                if token_hash and conf.get("session_token_hash") == token_hash:
                    owner_match = True
                elif clean_client and conf.get("origin_client_id") == clean_client:
                    owner_match = True
                if not owner_match:
                    continue
                if int(conf.get("confirmed_at") or 0) < int(since or 0):
                    continue
                matched.append({
                    "id": conf["id"],
                    "seq": int(conf.get("seq") or 0),
                    "donation_id": conf["donation_id"],
                    "payment_code": conf["payment_code"],
                    "amount_vnd": int(conf["amount_vnd"]),
                    "confirmed_at": int(conf["confirmed_at"]),
                })
            matched.sort(key=lambda item: (item["confirmed_at"], item["seq"], item["id"]))
            if after_confirmation_id:
                for idx, item in enumerate(matched):
                    if item["id"] == after_confirmation_id:
                        matched = matched[idx + 1 :]
                        break
            return [
                {
                    "id": item["id"],
                    "donation_id": item["donation_id"],
                    "payment_code": item["payment_code"],
                    "amount_vnd": item["amount_vnd"],
                    "confirmed_at": item["confirmed_at"],
                }
                for item in matched
            ]

    @staticmethod
    def _extract_reference_code(code: Any, content: Any) -> str | None:
        if isinstance(code, str) and code.strip():
            return code.strip().upper()
        if isinstance(content, str) and content.strip():
            m = REFERENCE_TOKEN_RE.search(content.upper())
            if m:
                return m.group(1)
        return None

    async def process_sepay_event_detailed(
        self,
        event: dict[str, Any],
        *,
        reconciliation: bool = False,
    ) -> dict[str, Any]:
        """Apply a verified transfer idempotently.

        - Preserves previously issued free-amount references for delayed transfers
          and multiple genuine transfers using the same saved QR.
        - Never classifies unrelated bank transfers as donations.
        - Guarantees duplicate transaction IDs neither double-count nor re-notify.
        """
        transaction_id = event.get("id")
        if reconciliation:
            valid_id = isinstance(transaction_id, str) and 0 < len(transaction_id.strip()) <= 128
        else:
            valid_id = type(transaction_id) is int and 0 < transaction_id < 2**63
        if not valid_id:
            return {
                "success": False,
                "newly_confirmed": False,
                "amount_vnd": None,
                "donation_id": None,
                "confirmation": None,
                "origin_client_id": None,
                "session_token_hash": None,
                "reason": "invalid_id",
            }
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
                    "confirmation": None,
                    "origin_client_id": existing.get("origin_client_id"),
                    "session_token_hash": None,
                    "reason": existing.get("reason"),
                }

            now = int(time.time())
            raw_code = event.get("code")
            content = event.get("content") or event.get("transaction_content")
            amount = event.get("amount_in" if reconciliation else "transferAmount")
            transfer_type = event.get("transfer_type" if reconciliation else "transferType")
            account = event.get("account_number" if reconciliation else "accountNumber")
            configured_account = os.getenv("SEPAY_DONATION_ACCOUNT", "").strip()
            legacy_station_code = get_legacy_station_donation_code()
            reference = event.get("reference_number" if reconciliation else "referenceCode")
            reference = reference if isinstance(reference, str) else None

            extracted_code = self._extract_reference_code(raw_code, content)
            reason = None
            confirmed_donation_id: str | None = None
            confirmed_amount: int | None = None
            confirmed_origin_client_id: str | None = None
            confirmed_token_hash: str | None = None
            confirmation_record: dict[str, Any] | None = None

            if transfer_type != "in":
                reason = "not_incoming"
            elif configured_account and account != configured_account:
                reason = "wrong_account"
            elif type(amount) is not int or not 0 < amount <= 2**53 - 1:
                reason = "invalid_amount"
            elif not extracted_code:
                reason = "missing_code"
            else:
                # Look up registered unique session reference first.
                match = next(
                    (
                        record
                        for record in self._state["donations"].values()
                        if str(record.get("payment_code") or "").upper() == extracted_code
                    ),
                    None,
                )
                if match is not None:
                    donation = self._from_data(match)
                    if not configured_account and not donation.requires_exact_amount:
                        reason = "account_not_configured"
                    elif donation.requires_exact_amount:
                        # Preserve strict exact-amount 1-time legacy behavior
                        if donation.status == EXPIRED or (donation.status == PENDING and donation.expires_at <= now):
                            reason = "expired_session"
                        elif donation.status != PENDING:
                            reason = "session_not_pending"
                        elif donation.amount_vnd != amount:
                            reason = "legacy_amount_mismatch"
                    if reason is None:
                        # Free-amount sessions accept delayed transfers AND multiple genuine transfers
                        # using the same saved/downloaded QR without ever rejecting a real payment.
                        donation.status = COMPLETED
                        donation.amount_vnd = amount
                        donation.completed_at = now
                        donation.provider_transaction_id = transaction_id
                        donation.provider_reference_code = reference
                        donation.confirmed_count = int(donation.confirmed_count or 0) + 1
                        donation.confirmed_total_vnd = int(donation.confirmed_total_vnd or 0) + amount
                        self._state["donations"][donation.id] = asdict(donation)

                        conf_seq = int(self._state.get("confirmation_seq") or 0) + 1
                        self._state["confirmation_seq"] = conf_seq
                        conf_id = f"cnf_{secrets.token_urlsafe(12)}"
                        conf_entry = {
                            "id": conf_id,
                            "seq": conf_seq,
                            "donation_id": donation.id,
                            "payment_code": donation.payment_code,
                            "origin_client_id": donation.origin_client_id,
                            "session_token_hash": donation.session_token_hash,
                            "amount_vnd": amount,
                            "confirmed_at": now,
                            "provider_transaction_id": transaction_id,
                            "provider_reference_code": reference,
                        }
                        self._state["confirmations"][conf_id] = conf_entry
                        confirmed_donation_id = donation.id
                        confirmed_amount = amount
                        confirmed_origin_client_id = donation.origin_client_id
                        confirmed_token_hash = donation.session_token_hash
                        confirmation_record = {
                            "id": conf_id,
                            "donation_id": donation.id,
                            "payment_code": donation.payment_code,
                            "amount_vnd": amount,
                            "confirmed_at": now,
                        }
                elif extracted_code == legacy_station_code:
                    # Backward compatibility for already-cached v4.0.5 static QRs only.
                    if not configured_account:
                        reason = "account_not_configured"
                    else:
                        donation = Donation(
                            id=f"don_legacy_{secrets.token_urlsafe(10)}",
                            payment_code=legacy_station_code,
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
                            origin_client_id=None,
                            origin_platform="esp32_legacy",
                            confirmed_count=1,
                            confirmed_total_vnd=amount,
                        )
                        self._state["donations"][donation.id] = asdict(donation)
                        conf_id = f"cnf_{secrets.token_urlsafe(12)}"
                        self._state["confirmations"][conf_id] = {
                            "id": conf_id,
                            "donation_id": donation.id,
                            "payment_code": legacy_station_code,
                            "origin_client_id": None,
                            "session_token_hash": None,
                            "amount_vnd": amount,
                            "confirmed_at": now,
                            "provider_transaction_id": transaction_id,
                            "provider_reference_code": reference,
                        }
                        confirmed_donation_id = donation.id
                        confirmed_amount = amount
                        confirmation_record = {
                            "id": conf_id,
                            "donation_id": donation.id,
                            "payment_code": legacy_station_code,
                            "amount_vnd": amount,
                            "confirmed_at": now,
                        }
                else:
                    reason = "unknown_code"

            success = reason is None
            events[event_key] = {
                "status": "processed" if success else "unmatched",
                "success": success,
                "reason": reason,
                "received_at": now,
                "reference_code": reference,
                "donation_id": confirmed_donation_id,
                "confirmed_amount_vnd": confirmed_amount,
                "origin_client_id": confirmed_origin_client_id,
                "confirmation_id": confirmation_record["id"] if confirmation_record else None,
                "payload": event,
            }
            self._save()
            return {
                "success": success,
                "newly_confirmed": success,
                "amount_vnd": confirmed_amount,
                "donation_id": confirmed_donation_id,
                "confirmation": confirmation_record,
                "origin_client_id": confirmed_origin_client_id,
                "session_token_hash": confirmed_token_hash,
                "reason": reason,
            }

    async def process_sepay_event(self, event: dict[str, Any], *, reconciliation: bool = False) -> bool:
        """Applies a transfer once. A false result is a valid unmatched verdict."""
        verdict = await self.process_sepay_event_detailed(event, reconciliation=reconciliation)
        return bool(verdict["success"])

    async def reconcile_transactions(self, transactions: list[dict[str, Any]], since_id: str | None) -> int:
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
