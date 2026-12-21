# Tomato Live — Order Dispatch & Live Tracking Backend

High-concurrency order dispatch, real-time rider tracking (SSE), signed payment webhooks, and grounded AI support backend built with **FastAPI** and **SQLite (WAL mode)**.

## Tech Stack
- **Framework:** FastAPI (Python 3.11+)
- **Database:** SQLite with WAL mode & atomic write locking (`threading.RLock`)
- **Async Worker:** `asyncio.Queue` background dispatch worker + offer timeout sweeper
- **Real-time Tracking:** Server-Sent Events (SSE)
- **Auth:** JWT with role-based access control (`customer`, `restaurant`, `rider`, `admin`)
- **Docs:** Interactive OpenAPI docs at `/docs`

## API Endpoints
- `POST /api/orders` (requires `Idempotency-Key` header)
- `GET /api/orders/{id}`
- `POST /api/orders/{id}/status` (`PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED` / `CANCELLED`)
- `POST /api/riders/{id}/location` (high-frequency pings; silent > 60s = offline)
- `GET /api/riders/{id}/offers`
- `POST /api/riders/{id}/offers/{offerId}/accept` (30s timeout, atomic single-assignment)
- `GET /api/orders/{id}/track` (SSE stream with live rider coordinates & ETA)
- `POST /api/payments/webhook` (HMAC-SHA256 signature verification & replay protection)
- `POST /api/support/ask` (grounded answers from real order data + delay classification)
- `POST /api/eval/actors` (controlled by `ENABLE_EVAL_HOOKS`)

## Running Locally
```bash
python -m venv venv
.\venv\Scripts\activate
pip install -r requirements.txt
uvicorn app.main:app --reload
