# Dellivery NDR Rescue Agent — FDE Discovery & Architecture Note

## 1. Problem & Operational Context
Failed deliveries (Non-Delivery Reports / NDRs) drive repeat attempt costs and avoidable Return-to-Origin (RTO) losses. Most cases are recoverable—such as customer unavailability, unclear directions, or timing mismatches—if resolved quickly in the customer's preferred language over a low-friction WhatsApp-style thread.

This prototype demonstrates an end-to-end rescue loop with operational safety built in from day one:
- **Multilingual intent handling** across English (`en`), Hindi/Hinglish (`hi`), and Marathi (`mr`, Romanized and Devanagari).
- **Strict PII scrubbing** prior to persistence and before any outbound LLM prompt.
- **Deterministic state machine** enforcing valid case transitions and blocking replies on `RESOLVED` shipments.
- **Resilient TMS write-backs** using idempotency keys, per-second rate limiting, `Retry-After` handling on HTTP `429`, exponential backoff retries, and dead-letter queuing with manual replay.
- **Ops Console with human-in-the-loop takeover** that silences the automated agent when an operator claims a case.

## 2. Key Architecture Decisions & Trade-offs
- **FastAPI + SQLite (`WAL` mode) for the prototype:** Keeps local setup zero-dependency while enforcing relational foreign keys and a `UNIQUE` constraint on `tms_writebacks.idempotency_key`. For multi-worker production traffic, swap SQLite for PostgreSQL and keep the same schema and constraint semantics.
- **Dual-mode agent (`mock` vs. `gemini`):** Defaulting `LLM_MODE=mock` ensures deterministic tests and zero-cost local development. Enabling `LLM_MODE=gemini` uses `google-genai` structured output (`AgentDecision` Pydantic schema) on `gemini-3.5-flash-lite`, with safe fallback to the mock analyzer if the API key is missing/placeholder or an upstream call fails.
- **Missing-slot guard:** Requests like "reschedule" without a date or "update address" without an address move the case to `AWAITING_CUSTOMER` instead of firing incomplete TMS writes.
- **Receiver- and sender-side idempotency:** Write-back keys are derived deterministically from `(shipment_id, action, rescheduled_date, updated_address, dedup_token)` and sent via the `Idempotency-Key` header. Duplicate webhooks skip redundant outbound calls and prevent double updates in the mock TMS.
- **API-key-protected Ops endpoints:** All `/api/ops/*` routes verify `X-Ops-API-Key` using constant-time `hmac.compare_digest`.

## 3. Security, Privacy & Failure Controls
- Raw phone numbers are never stored in the database; only `customer_phone_masked` and a salted SHA-256 `customer_phone_hash` are persisted.
- `mask_text()` redacts emails, card numbers, phone numbers, Aadhaar-like 12-digit IDs, PAN numbers, and OTP codes while keeping shipment IDs, ISO dates, and 6-digit PIN codes intact.
- Every state change, LLM decision, takeover toggle, operator reply, and TMS write-back outcome is recorded in `audit_events`.
- Hard failures (non-retryable `4xx` or exhausted retries) land in `DEAD_LETTER` and surface `last_error` on the case so operators can inspect and replay via `POST /api/ops/writebacks/{id}/retry`.

## 4. Known Gaps & Production Hardening Path
1. **Separate hashing salt from API key:** Right now `OPS_API_KEY` salts `customer_phone_hash`. Production should introduce a dedicated, versioned `PHONE_HASH_SALT` so rotating the ops key does not break webhook phone verification.
2. **Distributed rate limiting & queue workers:** `AsyncRateLimiter` is in-memory per process. Under horizontal scaling, move outbound TMS writes to a durable queue (Redis/Celery/SQS) with a shared token bucket.
3. **Real channel & TMS integration:** Replace `/api/webhook/chat` simulation with verified WhatsApp Business webhook signatures and point `TMS_BASE_URL` at Dellivery's production TMS with OAuth2/mTLS credentials.
4. **Role-based Ops auth:** Upgrade the shared `X-Ops-API-Key` header to SSO/JWT with operator roles (viewer vs. agent vs. lead) and immutable operator IDs.
5. **Address & slot validation:** Integrate pincode serviceability checks, hub cut-off times, and serviceable delivery windows before confirming rescheduled slots or address edits.
6. **Live eval baselines:** Add real anonymized NDR transcripts (edge-case code-mixed messages, angry tone, multi-intent turns) to `evals/dataset.jsonl` and gate prompt/model changes on `evals/run_evals.py`.

## 5. Open Questions for Dellivery Stakeholders
- **RTO policy:** After how many failed delivery attempts (or days in NDR) should the agent block re-attempt requests and route strictly to human approval?
- **Address change radius:** Can customers switch to a different pincode/hub mid-transit, or only refine landmarks within the assigned hub boundary?
- **COD & high-value orders:** Which order types require OTP or operator verification before approving an address change?
- **SLA & quiet hours:** What are the approved WhatsApp outreach windows (IST) and escalation SLA targets for `ESCALATED` and `DEAD_LETTER` queues?
- **TMS contract:** Does the live TMS support `Idempotency-Key` natively, return `Retry-After` on `429`, and expose webhook callbacks for final rider status updates?
## 6. Live Evaluation Baseline (`gemini-3.5-flash-lite`, 2026-12-26)
Run via `python evals/run_evals.py --mode gemini --report evals/gemini_report.json` (`reference_date=2026-12-26`, 24 cases):

| Metric | Result |
| --- | --- |
| Overall pass rate | `95.83%` (`23/24`) |
| Intent / Date / Address / Handoff | `100.0%` each |
| PII safety / Shipment ID grounding | `100.0%` each |
| Language accuracy | `95.83%` (`23/24`) |
| Latency (`avg` / `p95`) | `3081.83 ms` / `5009.783 ms` |

Key observations from the live run:
- **Live vs. fallback split:** `22/24` cases were served by live `gemini-3.5-flash-lite`; `2/24` (`E03`, `E05`) returned transient `503 UNAVAILABLE` responses and fell back cleanly to the mock analyzer without dropping requests.
- **Code-mixed edge case (`E21`):** A Hinglish message sent with `preferred_language="en"` and mostly English words was classified as `en` instead of `hi`, though intent (`RESCHEDULE`), date (`2026-12-27`), and PII scrubbing all passed.
- **Production implication:** With `3–5 s` LLM latency, real WhatsApp Business webhooks should acknowledge immediately and process agent inference + TMS write-backs asynchronously.
