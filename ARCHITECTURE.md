# Tomato Live — Architecture

## High-Level Flow
```text
Client / Simulator / Browser SSE
            │
            ▼
   FastAPI (app/main.py)
   ├── Auth & RBAC (JWT + X-Admin-Bootstrap-Key for eval admin)
   ├── Orders & Payment Webhooks (HMAC-SHA256 + idempotency)
   ├── Live Tracking SSE (asyncio.to_thread DB reads)
   └── AI Support (Gemini function-calling + deterministic fallback)
            │
            ▼
 Background Workers (app/worker.py)
   ├── dispatch_queue + queued_ids deduplication set
   ├── dispatch_worker_loop → asyncio.to_thread(create_offer_for_order)
   └── offer_timeout_sweeper_loop → expires stale offers & re-queues READY orders
            │
            ▼
 Database Layer (app/database.py)
   ├── Production: PostgreSQL (psycopg2 ThreadedConnectionPool + BoundedSemaphore(20))
   └── Local Dev: SQLite (WAL mode via SQLITE_PATH)
```

## Data Model
- **`users`**: `id`, `role` (`customer`, `restaurant`, `rider`, `admin`), `capacity`, `active_orders`, `lat`, `lng`, `last_seen`, `created_at`
- **`orders`**: `id`, `idempotency_key` (unique per `customer_id`), `customer_id`, `restaurant_id`, `rider_id`, `status` (`PLACED`, `ACCEPTED`, `READY`, `PICKED_UP`, `DELIVERED`, `CANCELLED`), `total`, `pickup_lat/lng`, `drop_lat/lng`, `payment_status`, `created_at`, `updated_at`
- **`offers`**: `id`, `order_id`, `rider_id`, `status` (`PENDING`, `ACCEPTED`, `REJECTED`, `EXPIRED`), `created_at`, `expires_at`
- **`processed_webhooks`**: `event_id` (primary key), `processed_at`

## Concurrency & Correctness Strategy
Instead of in-process locks (like `RLock`), correctness is enforced directly at the database level so it holds across concurrent threads and production PostgreSQL:

1. **Connection Pooling (`ThreadedConnectionPool` + `BoundedSemaphore(20)`):** Prevents exhausting Postgres connections under bursts and cleans up dead connections on `OperationalError`.
2. **Atomic Rider Capacity Guard (with Heartbeat):**
   ```sql
   UPDATE users SET active_orders = active_orders + 1, last_seen = ?
   WHERE id = ? AND active_orders < capacity
   ```
   Prevents a rider from exceeding their capacity during simultaneous offer accepts while treating accept itself as a freshness heartbeat.
3. **Atomic Order Assignment Guard:**
   ```sql
   UPDATE orders SET rider_id = ?, updated_at = ?
   WHERE id = ? AND rider_id IS NULL AND status = 'READY'
   ```
   Prevents double-assignment and cancel race conditions. If this fails, the transaction rolls back the capacity increment.
4. **Idempotency & Replay Protection (`ON CONFLICT DO NOTHING`):**
   - Orders: `UNIQUE(customer_id, idempotency_key)` prevents duplicate orders on retries.
   - Offers: `INSERT ... ON CONFLICT DO NOTHING` prevents PostgreSQL transaction aborts on concurrent offer creation.
   - Webhooks: `processed_webhooks(event_id)` ignores duplicate payment events safely.
5. **Offer Cooldown, Cancel Expiry & Queue Deduplication:**
   - `queued_ids` in `app/worker.py` stops the 2-second sweeper from pushing duplicate `order_id`s into the dispatch queue.
   - Cancelling an order immediately marks its `PENDING` offers as `EXPIRED` so rider slots aren't blocked.
   - `create_offer_for_order` excludes riders with a `PENDING` offer or an offer created within the last 120 seconds, avoiding permanent rider lockout.

## Trade-offs & Decisions
- **Hybrid LLM Function-Calling + Deterministic Fallback:** `POST /api/support/ask` uses Google Gemini (`gemini-2.5-flash`) with tools (`get_order_status`, `classify_delay_reason`) bound via closures to the authorized `order_id` to prevent prompt injection. It enforces an 8-second timeout, verifies the live DB status is included in the answer, and falls back to deterministic DB-grounded rules if `GEMINI_API_KEY` is unset or the upstream call fails.
- **Polling + Sweeper vs. External Broker (Redis/Celery):** An in-process `asyncio.Queue` with a DB-backed sweeper keeps free-tier single-worker deployment (`uvicorn app.main:app --host 0.0.0.0 --port $PORT`) simple while recovering unassigned `READY` orders automatically.
