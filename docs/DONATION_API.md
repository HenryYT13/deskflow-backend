# Donation API contract

The DeskFlow Backend is the only payment authority. Frontend and native clients send
donor input to this API and render the returned records. They never call SePay,
VietQR, or a bank directly; they never decide whether a transfer succeeded.

## Lifecycle

`pending` → `processing` → `completed` is the only successful path. `pending` can
also become `expired`; `failed` and `cancelled` are terminal administrative states.
Clients poll a pending donation every 3 seconds and stop on a terminal state.

New sessions accept one positive integer-VND transfer. The provider-recognized code
and configured receiving account identify the session. Payments that arrive after
the 24-hour session deadline are recorded as unmatched for manual review, even if
the bank booked them earlier. Unknown codes and second payments are also recorded
as unmatched. The verification webhook returns `{"success": false}` for those events.

## Endpoints

| Method | Path | Authentication | Purpose |
|---|---|---|---|
| `POST` | `/api/donations` | none | Create a pending donation. |
| `GET` | `/api/donations/{id}` | none | Fetch server-authoritative status and payment instructions. |
| `GET` | `/api/donations/{id}/payment-qr` | none | Backend proxy for the provider QR image. |
| `POST` | `/api/donations/history` | none | Fetch public records for up to 50 caller-held donation IDs. |
| `GET` | `/api/donations/statistics` | none | Fetch verified aggregate totals. |
| `GET` | `/api/donations/esp32-config` | none | Fetch public ESP32 VietQR bitmap (`qr_size`, `qr_bits`), bank, transfer reference, and confirmed totals (no secrets). |
| `POST` | `/api/webhooks/sepay/donations` | SePay Apikey or HMAC | Apply an incoming provider event idempotently and broadcast MQTT stats/confirmation on new completion. |

Donation identifiers are high-entropy receipts. Public responses intentionally omit
donor names and messages. The webhook raw event is retained only in the backend's
restricted donation data store and is never logged.

## Create request

```json
{}
```

The `201` response contains `donation` and, when configured, `payment`.
For a free-amount session, both have `amount_vnd: null` while it is pending.
On completion, `GET /api/donations/{id}` returns the actual `donation.amount_vnd`,
the provider transaction ID and completion time. History omits provider IDs.
The create route allows 120 sessions per minute per worker and returns HTTP 429
when that limit is reached.

Older clients can still submit an integer `amount_vnd` from 1,000 to 100,000,000.
Those sessions and existing fixed-amount records keep exact matching. Optional
names and messages are limited to 100 and 500 characters.

## Payment response

```json
{
  "bank": "VCB",
  "account": "configured server-side",
  "account_holder": "optional configured server-side display value",
  "amount_vnd": null,
  "memo": "DFDXXXXXXXX",
  "qr_image_url": "https://api.example/api/donations/don_.../payment-qr",
  "qr_payload": {
    "account": "configured server-side",
    "bank": "VCB",
    "amount_vnd": null,
    "memo": "DFDXXXXXXXX"
  }
}
```

`qr_image_url` always targets DeskFlow Backend. The backend alone builds the
provider request, fetches the image, validates its content type/size, and serves it
to the client.
The provider request omits `amount` for a free-amount session.

## Webhook security

The handler verifies `X-SePay-Signature` over `{timestamp}.{raw_body}` using
`SEPAY_DONATION_WEBHOOK_SECRET`, performs a ±5 minute replay-window check, and
compares values in constant time. The provider event and the donation transition
are persisted in a single atomic replace. Subsequent delivery of the same ID returns the original
verdict. HTTP 200 with `{"success": false}` is a final unmatched result; storage
failure must return a server error so the provider can retry.

## Reconciliation

The existing reconciliation helper uses SePay API
v2 `GET /transactions` with `transfer_type=in`, `transaction_date_sort=asc`, and
the stored `since_id` cursor. API-v2 transaction identifiers are separate from
webhook identifiers, so each source is stored idempotently and both apply the same
payment transition. The repository does not schedule this helper. Clients never
receive the API key or call this API.

## Testing and deployment

Run `PYTHONPATH=src python3 -m unittest discover -s tests -p test_donations.py -v`.
In SePay Test mode, use a separate account, HMAC secret and `DONATION_DATA_FILE`.
Use **Mô phỏng giao dịch** to verify a transfer with the displayed code, then check
that the UI displays the exact received amount. Also verify that omitting the code
leaves the session pending and creates an unmatched audit record.

Deploy backend before clients. Keep the existing `SEPAY_DONATION_WEBHOOK_SECRET`,
`SEPAY_DONATION_ACCOUNT`, `SEPAY_DONATION_BANK`,
`SEPAY_DONATION_ACCOUNT_HOLDER` and `SEPAY_DONATION_MEMO_PREFIX`. Verify that the
existing SePay code rule recognizes `DFD` followed by eight alphanumeric characters
and that the configured receiving account matches the webhook. Variables are listed
in `.env.example`. Back up `DONATION_DATA_FILE` and use a persistent directory with
restricted access. No schema migration is needed. Stop old writers before replacing
them, since they do not take the new sibling file lock. Workers on one host must
share the same local file. Independent hosts need shared transactional storage
before horizontal scaling. Review unmatched events in the restricted store.

## Error codes

`invalid_donation_amount`, `donor_name_too_long`, `donation_message_too_long`,
`donation_not_found`, `invalid_donation_history_request`,
`payment_instructions_unavailable`, and `payment_qr_unavailable` use the standard
DeskFlow error envelope.
