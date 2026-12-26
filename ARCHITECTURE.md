# Dellivery NDR Rescue Agent — Architecture

## 1. System Overview & Request Flow

```text
Customer / WhatsApp Webhook            Ops Operator (Browser)
  POST /api/webhook/chat                 GET / (app/static/index.html)
          |                                       |  X-Ops-API-Key
          v                                       v
+-------------------------------+      +-------------------------------+
| 1. Auth & PII Guard           |      | 6. Ops API (app/api/ops.py)   |
|    cases.py + pii.py          |      |    metrics / takeover / reply |
|    SHA-256 phone check (403)  |      |    write-back retry / audit   |
|    mask_text / mask_phone     |      +---------------+---------------+
+---------------+---------------+                      |
                v                                      |
+-------------------------------+                      |
| 2. Rescue Agent (agent.py)    |                      |
|    gemini-3.5-flash-lite      |                      |
|    (fallback -> mock mode)    |                      |
+---------------+---------------+                      |
                v                                      |
+-------------------------------+                      |
| 3. State Machine              |                      |
|    state_machine.py           |                      |
|    deterministic guards (409) |                      |
+---------------+---------------+                      |
                v                                      v
+----------------------------------------------------------------------+
| 4. SQLite Database — WAL Mode (app/db.py)                            |
|    ndr_cases | messages | tms_writebacks | audit_events              |
+-------------------------------+--------------------------------------+
                                | (only when an actionable slot exists)
                                v
+----------------------------------------------------------------------+
| 5. Resilient TMS Client (tms_client.py) -> mock_tms.py               |
|    AsyncRateLimiter -> Idempotency-Key -> backoff / Retry-After      |
|    exhausted retries -> DEAD_LETTER (manual replay via Ops API)      |
+----------------------------------------------------------------------+
```

### Runtime Boundary (Demo vs. Production)
- **Customer channel:** In production, customers stay on WhatsApp; the **Simulate Customer** bar in `app/static/index.html` stands in for the incoming Meta/Twilio/Gupshup webhook (`POST /api/webhook/chat`).
- **Operator channel:** Internal staff authenticate with `X-Ops-API-Key` in the Ops Console to claim takeovers, send masked replies (`POST /api/ops/cases/{shipment_id}/reply`), monitor metrics, and replay `DEAD_LETTER` TMS jobs.

## 2. Data Model (`app/db.py`, SQLite with `WAL` + Foreign Keys)

| Table | Primary Key / Constraints | Key Columns | Purpose |
| --- | --- | --- | --- |
| `ndr_cases` | `shipment_id` (PK) | `customer_name`, `customer_phone_masked`, `customer_phone_hash`, `preferred_language`, `status`, `failure_reason`, `delivery_attempt`, `current_address`, `rescheduled_date`, `updated_address`, `human_takeover`, `assigned_operator`, `last_error`, `created_at`, `updated_at` | Current NDR state, masked/hashed customer identity, extracted reschedule/address slots, and takeover assignment. |
| `messages` | `id` (PK), FK `shipment_id` -> `ndr_cases` (`ON DELETE CASCADE`) | `direction`, `sender`, `language`, `content_masked`, `detected_intent`, `created_at` | Conversation thread with PII masked prior to persistence. |
| `tms_writebacks` | `id` (PK), `idempotency_key` (`UNIQUE`), FK `shipment_id` -> `ndr_cases` (`ON DELETE CASCADE`) | `action`, `payload_json`, `status`, `attempts`, `response_code`, `response_body`, `last_error`, `created_at`, `updated_at` | Outbound TMS ledger supporting deduplication, retry tracking, and `DEAD_LETTER` replay. |
| `audit_events` | `id` (PK) | `shipment_id`, `event_type`, `metadata_json`, `created_at` | Append-only operational trail for case creation, `AGENT_DECISION`, takeovers, operator replies, and TMS outcomes. |

Indexes: `idx_messages_shipment_id`, `idx_writebacks_shipment_id`, `idx_audit_shipment_id`.

## 3. Core Safety & Resilience Controls
- **PII & Auth Guards (`app/services/pii.py`):** Phone numbers, emails, OTPs, card numbers, PAN, and Aadhaar-like 12-digit IDs are redacted before database storage and before LLM prompts, while shipment IDs (`DLV-...`), ISO dates, and 6-digit PIN codes remain intact. Raw phone numbers are never stored—only masked values and salted SHA-256 hashes.
- **Deterministic State Machine (`app/services/state_machine.py`):** The LLM never mutates case status directly. Incomplete requests (missing date or address) transition to `AWAITING_CUSTOMER` without calling the TMS; `SPEAK_TO_HUMAN` triggers `ESCALATED` + `human_takeover=true` (silencing bot replies); `RESOLVED` rejects late customer follow-ups with HTTP `409`.
- **Rate-Limited, Idempotent TMS Write-backs (`app/services/tms_client.py`):** Outbound calls pass through an `AsyncRateLimiter` (`TMS_RATE_LIMIT_PER_SEC`), attach a deterministic `Idempotency-Key` derived from `(shipment_id, action, rescheduled_date, updated_address, dedup_token)`, respect `Retry-After` on HTTP `429`, retry transient `5xx` errors with exponential backoff up to `TMS_MAX_RETRIES`, and park exhausted jobs in `DEAD_LETTER` for manual replay via `POST /api/ops/writebacks/{writeback_id}/retry`.
- **Constant-Time Ops Auth (`app/api/ops.py`):** All `/api/ops/*` endpoints validate `X-Ops-API-Key` using `hmac.compare_digest`.

## 4. Architecture Decisions & Trade-offs

| Decision | Why Chosen | Trade-off / Production Upgrade |
| --- | --- | --- |
| **SQLite (`WAL`)** | Zero external DB setup for local evaluation and clean relational foreign keys / `UNIQUE` constraints. | Single-node storage; ephemeral on free-tier cloud restarts. Move to PostgreSQL for multi-worker persistence. |
| **Dual-mode LLM (`mock` / `gemini-3.5-flash-lite`)** | Deterministic offline CI tests (`mock`) plus real multilingual structured output (`gemini`) with automatic fallback on API errors. | Live calls average `~3.08 s` (`p95 ~5.01 s`); production WhatsApp webhooks should ACK immediately and process asynchronously. |
| **In-memory `AsyncRateLimiter`** | Simple per-process ceiling with no extra infrastructure. | Not shared across replicas. Replace with Redis/SQS worker queues and a distributed token bucket in production. |
| **Shared `X-Ops-API-Key` header** | Fast setup for a prototype Ops Console and Swagger testing. | Also currently salts `customer_phone_hash`. Production should separate a versioned `PHONE_HASH_SALT` and replace the shared key with SSO/JWT RBAC. |
| **Built-in Mock TMS** | Enables repeatable live fault injection (`429`/`500`/`503`), retry verification, and dead-letter demos without an external dependency. | Swap `TMS_BASE_URL` for Dellivery's live TMS with OAuth2/mTLS once API contracts and webhook callbacks are confirmed. |

## 5. Known Gaps & Hardening Roadmap
- Keep customer-facing confirmation wording tentative ("queued / pending confirmation") until the TMS write-back returns HTTP `200`, rather than confirming updates while a job enters `DEAD_LETTER`.
- Normalize FastAPI `422` validation error arrays in the Ops Console toast handler (currently displays `[object Object]` on invalid inputs like a too-short address).
- Disable the `Take Over` / `Release Takeover` button on `RESOLVED` cases so toggling it does not clear the displayed `assigned_operator`.
- Wire outbound `OPERATOR_REPLY` messages to the WhatsApp Business Cloud API and avoid redacting approved official hub numbers sent directly to customers (keeping PII masked in storage and logs).
- Add pincode serviceability checks, hub cut-off times, COD/high-value address verification, and RTO attempt caps (detailed further in `docs/discovery_note.md`).

## 6. Evaluation Snapshot (`evals/gemini_report.json`)
Run on `2026-12-26` (`24` synthetic multilingual cases, `gemini-3.5-flash-lite`):
- **Overall pass rate:** `95.83%` (`23/24`) — `100%` on intent, date, address, handoff, PII safety, and shipment ID grounding.
- **Resilience:** `22/24` served live; `2/24` (`E03`, `E05`) hit transient `503 UNAVAILABLE` and fell back cleanly to the mock analyzer.
- **Latency:** `3081.83 ms` avg / `5009.783 ms` p95.
- **Offline tests:** `10/10` passing in `pytest tests/ -v`.
