# Donation API contract

The DeskFlow Backend is the only payment authority. Frontend and native clients send
donor input to this API and render the returned records. They never call SePay,
VietQR, or a bank directly; they never decide whether a transfer succeeded.

## Lifecycle

`pending` → `processing` → `completed` is the only successful path. `pending` can
also become `expired`; `failed` and `cancelled` are terminal administrative states.
Clients poll a pending donation every 3 seconds and stop on a terminal state.

The current policy is exact integer-VND matching. Payments for an unknown, expired,
already completed, non-incoming, or wrong-amount donation are recorded as unmatched
provider events and receive `{"success": false}` from the verification webhook.

## Endpoints

| Method | Path | Authentication | Purpose |
|---|---|---|---|
| `POST` | `/api/donations` | none | Create a pending donation. |
| `GET` | `/api/donations/{id}` | none | Fetch server-authoritative status and payment instructions. |
| `GET` | `/api/donations/{id}/payment-qr` | none | Backend proxy for the provider QR image. |
| `POST` | `/api/donations/history` | none | Fetch public records for up to 50 caller-held donation IDs. |
| `GET` | `/api/donations/statistics` | none | Fetch verified aggregate totals. |
| `POST` | `/api/webhooks/sepay/donations` | SePay HMAC | Apply an incoming provider event idempotently. |

Donation identifiers are high-entropy receipts. Public responses intentionally omit
donor names and messages. The webhook raw event is retained only in the backend's
restricted donation data store and is never logged.

## Create request

```json
{
  "amount_vnd": 50000,
  "donor_name": "Optional display name",
  "message": "Optional message",
  "anonymous": false
}
```

`amount_vnd` must be an integer from 1,000 to 100,000,000. Names are limited to
100 characters and messages to 500. A successful response is `201` with `donation`
and, when server payment configuration is present, `payment`.

## Payment response

```json
{
  "bank": "VCB",
  "account": "configured server-side",
  "account_holder": "optional configured server-side display value",
  "amount_vnd": 50000,
  "memo": "DFDXXXXXXXX",
  "qr_image_url": "https://api.example/api/donations/don_.../payment-qr",
  "qr_payload": {
    "account": "configured server-side",
    "bank": "VCB",
    "amount_vnd": 50000,
    "memo": "DFDXXXXXXXX"
  }
}
```

`qr_image_url` always targets DeskFlow Backend. The backend alone builds the
provider request, fetches the image, validates its content type/size, and serves it
to the client.

## Webhook security

The handler verifies `X-SePay-Signature` over `{timestamp}.{raw_body}` using
`SEPAY_DONATION_WEBHOOK_SECRET`, performs a ±5 minute replay-window check, and
compares values in constant time. The provider event `id` is persisted before its
verdict is computed; subsequent delivery of the same ID returns the original
verdict. HTTP 200 with `{"success": false}` is a final unmatched result; storage
failure must return a server error so the provider can retry.

## Reconciliation

When `SEPAY_DONATION_API_KEY` is configured, backend reconciliation uses SePay API
v2 `GET /transactions` with `transfer_type=in`, `transaction_date_sort=asc`, and
the stored `since_id` cursor. API-v2 transaction identifiers are separate from
webhook identifiers, so each source is stored idempotently and both apply the same
exact-match state transition. Clients never receive the API key or call this API.

## Error codes

`invalid_donation_amount`, `donor_name_too_long`, `donation_message_too_long`,
`donation_not_found`, `invalid_donation_history_request`,
`payment_instructions_unavailable`, and `payment_qr_unavailable` use the standard
DeskFlow error envelope.
