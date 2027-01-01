"""Dedicated Web Push (VAPID) subscription store and delivery for private donation confirmations.

Private VAPID keys are read exclusively from server environment variables
(`VAPID_PRIVATE_KEY`, `VAPID_PUBLIC_KEY`, `VAPID_SUBJECT`) and are never logged
or exposed to clients.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import logging
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

logger = logging.getLogger("DeskFlow.WebPush")


def hash_token(token: str | None) -> str | None:
    if not token or not isinstance(token, str) or not token.strip():
        return None
    return hashlib.sha256(token.strip().encode("utf-8")).hexdigest()


def get_vapid_public_key() -> str | None:
    key = os.getenv("VAPID_PUBLIC_KEY", "").strip()
    return key or None


def is_web_push_configured() -> bool:
    return bool(
        os.getenv("VAPID_PUBLIC_KEY", "").strip()
        and os.getenv("VAPID_PRIVATE_KEY", "").strip()
    )


class WebPushStore:
    """Atomically persisted Web Push subscriptions bound to donation sessions/clients."""

    def __init__(self, path: str | None = None) -> None:
        configured = path or os.getenv("DONATION_PUSH_SUBS_FILE", "data/push_subscriptions.json")
        self.path = Path(configured)
        self._subs: dict[str, dict[str, Any]] = {}
        self._load()

    @contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(self.path.name + ".lock")
        with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600), "rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._load()
            yield

    def _load(self) -> None:
        if not self.path.exists():
            self._subs = {}
            return
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            self._subs = data if isinstance(data, dict) else {}
        except Exception:
            self._subs = {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".pushsubs-", dir=str(self.path.parent))
        try:
            os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._subs, fh, ensure_ascii=False, separators=(",", ":"))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def upsert(
        self,
        *,
        subscription: dict[str, Any],
        origin_client_id: str | None,
        session_token_hash: str | None,
        lang: str = "vi",
    ) -> str:
        endpoint = str(subscription.get("endpoint") or "").strip()
        keys = subscription.get("keys")
        if not endpoint.startswith("https://") or not isinstance(keys, dict):
            raise ValueError("invalid_push_subscription")
        if not keys.get("p256dh") or not keys.get("auth"):
            raise ValueError("invalid_push_subscription")
        sub_id = hashlib.sha256(endpoint.encode("utf-8")).hexdigest()[:24]
        with self._locked():
            existing = self._subs.get(sub_id) or {}
            token_hashes = list(existing.get("session_token_hashes") or [])
            if session_token_hash and session_token_hash not in token_hashes:
                token_hashes.append(session_token_hash)
            self._subs[sub_id] = {
                "id": sub_id,
                "origin_client_id": origin_client_id or existing.get("origin_client_id"),
                "session_token_hashes": token_hashes[-20:],
                "lang": "en" if str(lang).lower().startswith("en") else "vi",
                "subscription": {
                    "endpoint": endpoint,
                    "keys": {
                        "p256dh": str(keys["p256dh"]),
                        "auth": str(keys["auth"]),
                    },
                },
                "updated_at": int(time.time()),
            }
            self._save()
        return sub_id

    def remove(self, sub_id: str) -> None:
        with self._locked():
            if sub_id in self._subs:
                del self._subs[sub_id]
                self._save()

    def matching_subscriptions(
        self,
        *,
        origin_client_id: str | None,
        session_token_hash: str | None,
    ) -> list[dict[str, Any]]:
        if not origin_client_id and not session_token_hash:
            return []
        with self._locked():
            out: list[dict[str, Any]] = []
            for item in self._subs.values():
                if origin_client_id and item.get("origin_client_id") == origin_client_id:
                    out.append(item)
                elif session_token_hash and session_token_hash in (item.get("session_token_hashes") or []):
                    out.append(item)
            return out


def _format_vnd_dots(amount_vnd: int) -> str:
    return f"{int(amount_vnd):,}".replace(",", ".")


def build_confirmation_copy(amount_vnd: int, lang: str = "vi") -> tuple[str, str]:
    amt = _format_vnd_dots(amount_vnd)
    if str(lang).lower().startswith("en"):
        return (
            "Thank you for supporting DeskFlow!",
            f"DeskFlow has received your donation of {amt} VND.",
        )
    return (
        "Cảm ơn bạn đã ủng hộ DeskFlow!",
        f"DeskFlow đã nhận được khoản ủng hộ {amt} ₫.",
    )


def _send_single_web_push(
    subscription_info: dict[str, Any],
    payload: dict[str, Any],
    vapid_private_key: str,
    vapid_subject: str,
) -> tuple[bool, bool]:
    """Send one Web Push message. Returns (delivered, should_prune)."""
    try:
        from pywebpush import WebPushException, webpush
    except Exception as exc:
        logger.warning("[WebPush] pywebpush unavailable: %s", exc)
        return False, False

    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    for attempt in range(2):
        try:
            webpush(
                subscription_info=subscription_info,
                data=body,
                vapid_private_key=vapid_private_key,
                vapid_claims={"sub": vapid_subject},
                ttl=3600,
                timeout=8,
            )
            return True, False
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in (404, 410):
                return False, True
            if attempt == 0 and (status is None or status >= 500):
                time.sleep(0.5)
                continue
            logger.warning("[WebPush] Delivery failed (status=%s)", status)
            return False, False
        except Exception as exc:
            logger.warning("[WebPush] Unexpected delivery error: %s", exc)
            return False, False
    return False, False


async def dispatch_donation_web_push(
    store: WebPushStore,
    *,
    origin_client_id: str | None,
    session_token_hash: str | None,
    confirmation_id: str,
    donation_id: str,
    amount_vnd: int,
) -> int:
    """Deliver private Web Push notifications ONLY to the originating client's subscriptions."""
    if not is_web_push_configured():
        return 0
    vapid_private = os.getenv("VAPID_PRIVATE_KEY", "").strip()
    vapid_subject = os.getenv("VAPID_SUBJECT", "mailto:support@thetechdude.io.vn").strip()
    targets = store.matching_subscriptions(
        origin_client_id=origin_client_id,
        session_token_hash=session_token_hash,
    )
    if not targets:
        return 0

    delivered_count = 0
    for item in targets:
        title, body = build_confirmation_copy(amount_vnd, item.get("lang", "vi"))
        payload = {
            "type": "donation_confirmed",
            "confirmation_id": confirmation_id,
            "donation_id": donation_id,
            "amount_vnd": int(amount_vnd),
            "title": title,
            "body": body,
            "url": "/donate",
        }
        ok, prune = await asyncio.to_thread(
            _send_single_web_push,
            item["subscription"],
            payload,
            vapid_private,
            vapid_subject,
        )
        if ok:
            delivered_count += 1
        elif prune:
            store.remove(item["id"])
    return delivered_count
