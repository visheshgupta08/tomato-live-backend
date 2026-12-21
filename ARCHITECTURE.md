
# Architecture Overview

## Core Components
1. **Order & API Layer (`app/main.py`):** Handles JWT role authentication, Pydantic input validation, idempotent order creation (`Idempotency-Key`), and consistent JSON error formatting.
2. **Database & Locking (`app/database.py`):** Uses SQLite in WAL mode with `busy_timeout=30000` and a process-level `threading.RLock` so concurrent dispatch and acceptance requests execute atomically with zero double-assignments.
3. **Async Dispatch Worker (`app/worker.py` & `app/services.py`):**
   - When an order transitions to `READY`, its ID is pushed to an in-memory `asyncio.Queue` (never blocking the HTTP request).
   - The background worker selects the nearest online rider (`last_seen >= now - 60s`) with spare capacity (`active_orders < capacity`) within a 10 km Haversine radius and creates a 30-second offer.
   - A sweeper task runs every 2 seconds to expire timed-out offers and re-dispatch orders to the next nearest eligible rider.
4. **Live Tracking Gateway:** `GET /api/orders/{id}/track` streams Server-Sent Events (SSE) every 2 seconds with rider coordinates, online status, and dynamic Haversine-based ETA.
5. **Payment Webhook Security:** `POST /api/payments/webhook` validates `X-Signature: t=<unix>,v1=<hex>` using `HMAC-SHA256` against `<t>.<raw_body>`, rejects timestamps older than 5 minutes, and stores `event_id` in `processed_webhooks` for idempotency.
6. **Grounded AI Support:** `POST /api/support/ask` queries the live database snapshot directly before answering, preventing hallucinated statuses and classifying operational delay reasons.

## Key Trade-offs
- **SQLite (WAL) vs PostgreSQL/Redis:** Chosen for single-deployable simplicity and zero external dependency failures on free-tier hosting, while preserving strict ACID transactions and atomic `WHERE rider_id IS NULL` guards. For horizontal multi-instance scaling, the lock/queue layer can be swapped to Redis (Redlock + Redis GEO + Redis Streams) and PostgreSQL (`SELECT ... FOR UPDATE SKIP LOCKED`).
