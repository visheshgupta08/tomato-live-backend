# Tomato Live Backend

High-concurrency order dispatch, real-time rider tracking (SSE), signed payment webhooks, and grounded ops support backend built with **FastAPI**, **PostgreSQL** (production via `psycopg2` `ThreadedConnectionPool`), and **SQLite** (local dev).

## Key Features
- **Dual Database Mode:** Uses PostgreSQL automatically when `DATABASE_URL` is set, otherwise falls back to local SQLite (`WAL` mode).
- **Concurrency & Race Safety:**
  - `ThreadedConnectionPool` wrapped with `BoundedSemaphore(20)` and dead-connection cleanup on `OperationalError`.
  - Atomic rider capacity check (`UPDATE users SET active_orders = active_orders + 1 WHERE id = ? AND active_orders < capacity`).
  - Atomic order assignment (`WHERE id = ? AND rider_id IS NULL AND status = 'READY'`).
  - Concurrent-safe idempotency and webhook replay protection via `INSERT ... ON CONFLICT DO NOTHING`.
- **Non-blocking Async:** Background dispatch worker (with `queued_ids` deduplication), offer timeout sweeper, and SSE live-tracking reads run via `asyncio.to_thread`.
- **Security:** Role-based JWT auth, `X-Admin-Bootstrap-Key` guard for minting admin tokens in eval hooks, `?token=` query auth for browser `EventSource` SSE, HMAC-SHA256 webhook signature & timestamp validation, and rupee/paise amount verification.
- **Grounded Ops Support (`POST /api/support/ask`):** Rule-based deterministic tool routing (`get_order_snapshot`, `check_payment_status`, `check_rider_location`) that always returns the live database status first, hides ETA for terminal states (`DELIVERED`/`CANCELLED`), and reports ops delay reasons without inventing status.

## Environment Variables
Copy `.env.example` to `.env` or configure on Render:
- `DATABASE_URL` — PostgreSQL connection string (leave blank for local SQLite)
- `JWT_SECRET` — fixed random secret string
- `ADMIN_BOOTSTRAP_KEY` — secret header (`X-Admin-Bootstrap-Key`) required to mint an admin token via `/api/eval/actors`
- `PAYMENT_WEBHOOK_SECRET` — HMAC secret for `/api/payments/webhook`
- `ENABLE_EVAL_HOOKS` — `true` to enable `/api/eval/actors`

## Local Setup & Tests
```bash
pip install -r requirements.txt
pytest -q
uvicorn app.main:app --reload --port 8000
Interactive API docs: http://127.0.0.1:8000/docs
```

## Load Simulator
With the server running on port 8000:
```bash
python simulator.py
```
