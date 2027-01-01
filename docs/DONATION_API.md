# Donation API Contract (v4.0.6)

The DeskFlow Backend is the sole payment authority. Clients never call SePay,
VietQR, or banking providers directly, never hardcode payment details, and never
display payment confirmation before an authenticated SePay webhook is persisted.

## Key v4.0.6 Architecture

- **Cryptographically secure unique references everywhere:** Every session (including
  every ESP32 station) receives a random server-generated reference `DFD<8-alnum>`
  (unambiguous alphabet `23456789ABCDEFGHJKLMNPQRSTUVWXYZ`) combined with
  `SEPAY_DONATION_MEMO_PREFIX`.
- **Canonical local VietQR PNG & ESP32 bitmap:** Generated locally from the exact
  same NAPAS/VietQR EMVCo payload (with Tag `54` strictly omitted so donors enter
  any desired amount in their banking app) using `qrcode[pil]` (`ERROR_CORRECT_M`,
  4-module quiet zone, pure black on white, integer module scaling). Zero dependency
  on external `vietqr.app`.
- **Durable multi-transfer & delayed reconciliation:** Previously issued references
  remain reconcilable even after closing the QR screen or generating a refreshed QR.
  Multiple genuine transfers using one downloaded QR are each persisted under their
  own transaction ID without duplicate notifications or rejected transfers.
- **Strict privacy isolation:**
  - Private confirmations are scoped by originating `client_id` / `session_token`
    (hashed with SHA-256) or `station_id` (`deskflow/station/<station_id>/donation/confirmed`).
  - Only anonymous aggregate statistics (`completed_count`, `completed_amount_vnd`)
    are broadcast globally (`deskflow/donation/stats` and SSE `donation_stats`).

## Endpoints

| Method | Path | Authentication | Purpose |
|---|---|---|---|
| `POST` | `/api/donations` | optional Bearer / `session_token` | Create or reuse active unique random donation session (`client_id`, `platform`, `reuse_active`, `refresh`). Returns `{success, donation, payment, session_token}`. |
| `GET` | `/api/donations/{id}` | none | Fetch server-authoritative status and payment instructions. |
| `GET` | `/api/donations/{id}/payment-qr` | none | Local high-resolution VietQR PNG (`?download=1` adds `Content-Disposition: attachment`). |
| `GET` | `/api/donations/confirmations` | `X-Donation-Session-Token` or Bearer | Fetch private verified confirmations for the calling session/client (`?after_confirmation_id=...` cursor replay). Returns `401` if unauthorized. |
| `GET` | `/api/donations/push/vapid-public-key` | none | Fetch configured Web Push VAPID public key (`{configured, public_key}`). |
| `POST` | `/api/donations/push/subscribe` | `client_id` / `session_token` | Register or update a Web Push subscription for private donation confirmations. |
| `POST` | `/api/donations/history` | none | Fetch public records for up to 50 caller-held donation IDs. |
| `GET` | `/api/donations/statistics` | none | Fetch verified anonymous community totals. |
| `GET` | `/api/donations/esp32-config` | none | Fetch station-specific unique random VietQR bitmap (`?station_id=<mac>`), bank, reference, and aggregate totals. |
| `POST` | `/api/webhooks/sepay/donations` | SePay Apikey or HMAC | Authenticate, validate receiving account & incoming transfer, persist transaction idempotently, broadcast global stats, route private station MQTT confirmation & Web Push. |

## MQTT Topics & Least-Privilege ACLs

- `deskflow/donation/stats` (retained, global read for stations) — anonymous aggregate totals only.
- `deskflow/station/<station_id>/donation/session` (retained, private read for `<station_id>`) — unique random QR bitmap & reference.
- `deskflow/station/<station_id>/donation/confirmed` (non-retained, private read for `<station_id>`) — private verified donation confirmation (`confirmation_id`, `amount_vnd`, `payment_code`).
- `deskflow/station/<station_id>/donation/request` (private write for `<station_id>`) — `ensure_session`, `refresh_session`, and reconnect missed-confirmation replay via `last_confirmation_id`.

## Testing

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p test_donations.py -v
```
