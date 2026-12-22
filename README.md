# Tomato Live Backend

High-concurrency order dispatch, real-time rider tracking (SSE), signed payment webhooks, and grounded AI support backend built with **FastAPI**, **PostgreSQL** (production via `psycopg2` `ThreadedConnectionPool`), and **SQLite** (local dev).

## Key Features
- **Dual Database Mode:** Uses PostgreSQL automatically when `DATABASE_URL` is set, otherwise falls back to local SQLite (`WAL` mode).
- **Concurrency & Race Safety:**
  - `ThreadedConnectionPool` wrapped with `BoundedSemaphore(20)` and dead-connection cleanup on `OperationalError`.
  - Atomic rider capacity check (`UPDATE users SET active_orders = active_orders + 1 WHERE id = ? AND active_orders < capacity`).
  - Atomic order assignment (`WHERE id = ? AND rider_id IS NULL AND status = 'READY'`).
  - Concurrent-safe idempotency and webhook replay protection via `INSERT ... ON CONFLICT DO NOTHING`.
- **Non-blocking Async:** Background dispatch worker, offer timeout sweeper, and SSE live-tracking reads run via `asyncio.to_thread`.
- **Security:** Role-based JWT auth, `?token=` query auth for browser `EventSource` SSE, HMAC-SHA256 webhook signature & timestamp validation, and rupee/paise amount verification.
- **Grounded AI Support (`POST /api/support/ask`):** Question-aware tool routing (`get_order_snapshot`, `check_payment_status`, `check_rider_location`) with deterministic ops delay diagnostics.

## Environment Variables
Copy `.env.example` to `.env` or configure on Render:
- `DATABASE_URL` — PostgreSQL connection string (leave blank for local SQLite)
- `ENABLE_EVAL_HOOKS` — `true` to enable `/api/eval/actors` (includes `admin` token)
- `JWT_SECRET` — fixed random secret string
- `PAYMENT_WEBHOOK_SECRET` — HMAC secret for `/api/payments/webhook`

## Local Setup & Tests
```bash
pip install -r requirements.txt
pytest -v
uvicorn app.main:app --reload
```

## Load Simulator
With the server running on port 8000:
```bash
python simulator.py
```
