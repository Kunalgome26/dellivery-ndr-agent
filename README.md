# Dellivery NDR Rescue Agent

Multilingual WhatsApp-style Non-Delivery Report (NDR) rescue agent with PII masking, idempotent rate-limited TMS write-backs, automated evaluations, and an Ops Console UI.

## Features
- **Multilingual rescue agent (`en`, `hi`/Hinglish, `mr`/Marathi):** Handles both Romanized and Devanagari messages using deterministic `mock` mode or structured `gemini` output (`gemini-3.5-flash-lite` via `google-genai`) with automatic fallback.

- **PII protection:** Masks phone numbers, emails, OTPs, cards, Aadhaar, and PAN before persistence and before LLM calls; stores only masked and hashed phone numbers.
- **State machine guards:** Validates case transitions (`OPEN`, `AWAITING_CUSTOMER`, `RESCHEDULED`, `ADDRESS_UPDATED`, `RETURN_TO_ORIGIN`, `ESCALATED`, `RESOLVED`) and keeps incomplete requests in `AWAITING_CUSTOMER`.
- **Resilient TMS write-backs:** `Idempotency-Key` deduplication, per-second rate limiting, `Retry-After` handling for `429`, exponential backoff retries, `DEAD_LETTER` persistence, and manual retry replay.
- **Ops Console & Mock TMS:** Single-page UI at `/` for case intake, simulated customer chats, human takeover, operator replies, fault injection (`429`/`500`/`503`), and audit inspection.
- **Tests & evals:** 10 automated `pytest` tests and a 24-case multilingual evaluation harness in `evals/`.

## Project Layout
```text
dellivery-ndr-agent/
├── app/
│   ├── main.py                  # FastAPI entry point & static UI serving
│   ├── config.py                # Pydantic settings loaded from .env
│   ├── db.py                    # SQLite schema & connection context manager
│   ├── schemas.py               # Pydantic v2 contracts & enums
│   ├── api/
│   │   ├── cases.py             # Case CRUD & WhatsApp-style chat webhook
│   │   ├── ops.py               # API-key-protected Ops Console routes
│   │   └── mock_tms.py          # Local idempotent TMS receiver + fault injector
│   ├── services/
│   │   ├── agent.py             # Multilingual mock + Gemini structured analyzer
│   │   ├── pii.py               # Masking & SHA-256 phone hashing
│   │   ├── state_machine.py     # NDR transition rules
│   │   └── tms_client.py        # Rate-limited, retrying idempotent TMS client
│   └── static/
│       └── index.html           # Ops Console UI
├── tests/
│   └── test_ndr_agent.py        # Unit & end-to-end pytest suite
├── evals/
│   ├── dataset.jsonl            # 24 multilingual eval cases
│   └── run_evals.py             # Accuracy, grounding, PII safety & latency scorer
├── docs/
│   └── discovery_note.md        # FDE discovery, trade-offs & hardening notes
├── .env                         # Local configuration (gitignored)
├── requirements.txt
└── README.md
```

## Quick Start (Windows PowerShell)

```powershell
# 1. Activate virtual environment
.\venv\Scripts\Activate.ps1

# 2. Install dependencies
python -m pip install -r requirements.txt

# 3. Run the FastAPI server + Ops Console
python -m uvicorn app.main:app --reload
```

Open:
- **Ops Console:** `http://127.0.0.1:8000/`
- **Swagger API Docs:** `http://127.0.0.1:8000/docs`
- **Health Check:** `http://127.0.0.1:8000/health`

Default dev Ops Console API key (set in `.env`): `dev-ops-key`.

## Environment Variables (`.env`)
| Variable | Default | Purpose |
| --- | --- | --- |
| `APP_ENV` | `development` | Runtime environment label |
| `DATABASE_URL` | `sqlite:///./dellivery_ndr.db` | SQLite database path |
| `LLM_MODE` | `mock` | `mock` (deterministic) or `gemini` (live LLM with fallback) |
| `GEMINI_API_KEY` | placeholder | Google AI API key when `LLM_MODE=gemini` |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Gemini model ID for structured decisions |
| `TMS_BASE_URL` | `http://127.0.0.1:8000/mock-tms` | Outbound TMS write-back base URL |
| `TMS_RATE_LIMIT_PER_SEC` | `2` | Outbound TMS call ceiling per second |
| `TMS_MAX_RETRIES` | `3` | Retry attempts before `DEAD_LETTER` |
| `TMS_TIMEOUT_SECONDS` | `5.0` | HTTP request timeout |
| `OPS_API_KEY` | `dev-ops-key` | Required in `X-Ops-API-Key` for `/api/ops/*` |

## API Endpoints

**System**
- `GET /health` — Service status, environment, and LLM mode

**Cases & Chat**
- `POST /api/cases` — Create an NDR case (masks and hashes `customer_phone`)
- `GET /api/cases` — List cases (optional `?status=` and `?human_takeover=` filters)
- `GET /api/cases/{shipment_id}` — Fetch case metadata, masked messages, and TMS write-backs
- `POST /api/webhook/chat` — Process a customer message, mask PII, run agent, update state, and send TMS write-back

**Ops Console (`X-Ops-API-Key` required)**
- `GET /api/ops/metrics` — Totals, counts by status, active takeovers, write-back breakdown, and recovery rate
- `POST /api/ops/cases/{shipment_id}/takeover` — Activate or release human takeover
- `POST /api/ops/cases/{shipment_id}/reply` — Send masked operator message and optionally transition/resolve status
- `GET /api/ops/writebacks` — List write-backs (optional `?status=DEAD_LETTER`)
- `POST /api/ops/writebacks/{writeback_id}/retry` — Replay a `FAILED` or `DEAD_LETTER` write-back using its original idempotency key
- `GET /api/ops/audit` — View recent audit events (optional `?shipment_id=&limit=`)

**Mock TMS**
- `GET /mock-tms/config` / `POST /mock-tms/config` — Configure simulated failures (`fail_next_n`, `fail_status_code`)
- `POST /mock-tms/reset` — Clear simulated faults and recorded writes
- `GET /mock-tms/writebacks` / `POST /mock-tms/writebacks` — Inspect or receive idempotent write-backs

## Running Tests & Evaluations

```powershell
# Automated unit & integration tests (isolated temp SQLite DBs)
python -m pytest tests/ -v

# Run 24-case multilingual eval suite (mock mode)
python evals/run_evals.py

# Benchmark live Gemini after setting a valid GEMINI_API_KEY in .env
python evals/run_evals.py --mode gemini
```

Eval runs print per-case checks and latency metrics (`avg_latency_ms`, `p95_latency_ms`) and write the detailed JSON report to `evals/latest_report.json`.

## 3-Minute Demo Walkthrough
1. Open `http://127.0.0.1:8000/` and create a case (e.g., `DLV-4001`).
2. Click **Hinglish Reschedule** and **PII Mask Test** to verify Hindi/Hinglish date extraction, masked chat storage, and a `SUCCESS` TMS write-back.
3. Set **Mock TMS Fault Injection** to `5` failures (`503`), create a second case, and trigger a reschedule to see it land in `DEAD_LETTER`; reset Mock TMS and click **Retry Write-back**.
4. Click **Escalate** (or **Take Over**), send another customer message to show bot silence, then reply as operator and mark `RESOLVED`.
