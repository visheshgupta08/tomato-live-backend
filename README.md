# Tomato Live Backend

High-concurrency order dispatch, real-time rider tracking (SSE), signed payment webhooks, and grounded AI support backend built with **FastAPI**, **PostgreSQL** (`psycopg2` `ThreadedConnectionPool`), and **SQLite** (local dev).

## Live URL & Docs
- **Live Base URL:** https://tomato-live-backend-pn6v.onrender.com *(redirects to `/docs`)*
- **Interactive OpenAPI Docs:** https://tomato-live-backend-pn6v.onrender.com/docs

## Feature Status
- **Auth & Roles (M1):** Role-based JWT (`customer`, `restaurant`, `rider`, `admin`), input validation, and consistent error responses.
- **State Machine & Idempotency (M2):** Legal order transitions (`PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED`, plus cancellation), atomic `409 Conflict` guards, and `Idempotency-Key` support.
- **Rider Locations (M3):** High-frequency GPS pings with 60-second offline detection (`accept_offer` acts as a heartbeat).
- **Async Dispatch & Race Safety (M4):** Single-process background dispatch worker with queue deduplication, offer timeout sweeper, `INSERT ... ON CONFLICT DO NOTHING` (PostgreSQL-safe), atomic rider capacity checks (`active_orders < capacity`), and automatic pending-offer expiry on order cancellation.
- **Live Tracking & ETA (M5):** SSE streaming endpoint `GET /api/orders/:id/track?token=...` with live ETA updates.
- **Signed Payment Webhooks (M6):** HMAC-SHA256 signature validation, timestamp check, replay protection (`processed_webhooks`), event-type filtering (`payment.succeeded`), and exact amount verification.
- **AI Order Support (M7):** `POST /api/support/ask` powered by Google Gemini (`gemini-2.5-flash`) with tools bound strictly to the authorized `order_id` (prevents prompt injection), real `tools_used` tracking, 8s timeout, and automatic deterministic fallback if GEMINI_API_KEY is unset or fails, plus per-user rate limiting (10 req/min, returning 429 Too Many Requests with Retry-After header).

## Test Logins & Automated Eval Hooks
Test tokens are minted dynamically via `POST /api/eval/actors` (requires `ENABLE_EVAL_HOOKS=true` and `X-Admin-Bootstrap-Key` header for admin tokens).

## Environment Variables
- `DATABASE_URL` — PostgreSQL connection string (leave blank for local SQLite)
- `SQLITE_PATH` — optional local SQLite file path (defaults to `tomato_live.db`)
- `JWT_SECRET` — fixed random secret string
- `ADMIN_BOOTSTRAP_KEY` — secret header (`X-Admin-Bootstrap-Key`) required to receive the admin entry in `/api/eval/actors`
- `PAYMENT_WEBHOOK_SECRET` — HMAC secret for verifying payment webhooks
- `ENABLE_EVAL_HOOKS` — `true` to enable `/api/eval/actors`
- `GEMINI_API_KEY` — Google Gemini API key for `/api/support/ask` (optional; falls back to deterministic mode if unset)
- `PYTHON_VERSION` — set to `3.12.7` on Render

## Local Setup & Tests
```bash
pip install -r requirements.txt
pytest -q
uvicorn app.main:app --reload --port 8000
```
Interactive API docs: `http://127.0.0.1:8000/docs`

## Production Start Command (Render)
Use a **single worker** because the background dispatch queue is in-memory:
```bash
uvicorn app.main:app --host 0.0.0.0 --port $PORT
```

## Load Simulator
With the server running on port 8000 (or `BASE_URL` pointing to Render):
```bash
python simulator.py
```

### Latest Verified Live Run (Render + Neon PostgreSQL)
- **Result:** `Created: 300 | Accepted: 300 | Delivered: 300`
- **Status:** `SUCCESS: Zero capacity violations & all orders delivered!`


## AI Usage Log
- **Gemini:** Used for initial backend architecture design, P0/P1 concurrency fixes, `app/ai_support.py` Gemini function-calling integration, `simulator.py` 2-phase test script, and documentation updates.
- **Claude:** Used for cross-file code reviews, uncovering PostgreSQL transaction abort risks, prompt-injection tool binding, `accept_offer` heartbeat handling, cancel offer expiry, and test isolation (`conftest.py`).
