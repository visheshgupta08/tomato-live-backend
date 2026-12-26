import asyncio
import hashlib
import hmac
import json
import time
import uuid
import logging
import traceback
import os
import threading
from collections import defaultdict
from contextlib import asynccontextmanager
from typing import Optional
from decimal import Decimal, InvalidOperation
from app.ai_support import ask_support_agent

from fastapi import Depends, FastAPI, Header, HTTPException, Query,Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.responses import RedirectResponse

from app.auth import create_access_token, get_current_user, require_roles, decode_access_token
from app.config import (
    DEFAULT_RIDER_CAPACITY,
    ENABLE_EVAL_HOOKS,
    PAYMENT_WEBHOOK_SECRET,
    RIDER_OFFLINE_SECONDS,
    WEBHOOK_TOLERANCE_SECONDS,
)
from app.database import get_db, init_db
from app.services import (
    estimate_eta_minutes,
    haversine_km,
    is_valid_transition,
)
from app.worker import (
    enqueue_order_for_dispatch,
    start_background_workers,
    stop_background_workers,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    start_background_workers()
    yield
    stop_background_workers()


app = FastAPI(
    title="Tomato Live - Order Dispatch & Live Tracking Backend",
    description="High-concurrency order dispatch, real-time rider tracking, signed payment webhooks, and grounded AI support.",
    version="1.0.0",
    lifespan=lifespan,
)

@app.get("/")
def root():
    return RedirectResponse(url="/docs")


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    tb = traceback.format_exc()
    with open("errors.log", "a", encoding="utf-8") as f:
        f.write(f"\n=== {request.method} {request.url.path} ===\n{tb}\n")
    print(f"500 ERROR on {request.method} {request.url.path}:\n{tb}", flush=True)
    return JSONResponse(
        status_code=500,
        content={"error": {"code": 500, "message": "Internal server error"}},
    )

# ----------------- Consistent Error Handlers -----------------
@app.exception_handler(StarletteHTTPException)
async def custom_http_exception_handler(request: Request, exc: StarletteHTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.status_code, "message": str(exc.detail)}},
    )

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": 422,
                "message": "Request validation failed",
                "details": exc.errors(),
            }
        },
    )


# ----------------- Helpers -----------------
def assert_order_access(order, user: dict):
    """Allow only admin, the order's customer, its restaurant, or its assigned rider."""
    if user["role"] == "admin":
        return
    if user["role"] == "customer" and order["customer_id"] == user["id"]:
        return
    if user["role"] == "restaurant" and order["restaurant_id"] == user["id"]:
        return
    if user["role"] == "rider" and order["rider_id"] == user["id"]:
        return
    raise HTTPException(status_code=403, detail="Not authorized to access this order")


# ----------------- Pydantic Schemas -----------------
class EvalNear(BaseModel):
    lat: float = 28.6139
    lng: float = 77.2090


class EvalActorsRequest(BaseModel):
    riders: int = Field(default=1, ge=0, le=500)
    restaurants: int = Field(default=1, ge=0, le=200)
    customers: int = Field(default=1, ge=0, le=500)
    near: EvalNear = EvalNear()
    rider_capacity: int = Field(default=DEFAULT_RIDER_CAPACITY, ge=1, le=10)


class OrderItem(BaseModel):
    price: float = 0.0
    quantity: int = 1
    name: Optional[str] = None
    id: Optional[str] = None

class CreateOrderRequest(BaseModel):
    restaurant_id: Optional[str] = None
    restaurantId: Optional[str] = None
    total: Optional[float] = None
    items: Optional[list[OrderItem]] = None
    pickup_lat: Optional[float] = None
    pickup_lng: Optional[float] = None
    drop_lat: Optional[float] = None
    drop_lng: Optional[float] = None


class UpdateStatusRequest(BaseModel):
    status: str


class RiderLocationRequest(BaseModel):
    lat: float
    lng: float


class SupportAskRequest(BaseModel):
    order_id: str
    question: str


# ----------------- Health Check -----------------
@app.get("/")
def root():
    return {"service": "Tomato Live Backend", "status": "ok", "docs": "/docs"}


# ----------------- Automated Eval Hook -----------------
@app.post("/api/eval/actors")
def create_eval_actors(
    payload: EvalActorsRequest,
    x_admin_bootstrap_key: Optional[str] = Header(None, alias="X-Admin-Bootstrap-Key"),
):
    if not ENABLE_EVAL_HOOKS:
        raise HTTPException(status_code=403, detail="Eval hooks are disabled")

    now = time.time()
    riders_out, restaurants_out, customers_out = [], [], []

    with get_db() as conn:
        for i in range(payload.riders):
            uid = f"rider_{uuid.uuid4().hex[:8]}"
            token = create_access_token(uid, "rider")
            lat = payload.near.lat + (i % 10) * 0.001
            lng = payload.near.lng + (i // 10) * 0.001
            conn.execute(
                """
                INSERT INTO users (id, role, capacity, active_orders, lat, lng, last_seen, created_at)
                VALUES (?, 'rider', ?, 0, ?, ?, ?, ?)
                """,
                (uid, payload.rider_capacity, lat, lng, now, now),
            )
            riders_out.append(
                {"id": uid, "token": token, "capacity": payload.rider_capacity}
            )

        for _ in range(payload.restaurants):
            uid = f"rest_{uuid.uuid4().hex[:8]}"
            token = create_access_token(uid, "restaurant")
            conn.execute(
                """
                INSERT INTO users (id, role, capacity, active_orders, lat, lng, last_seen, created_at)
                VALUES (?, 'restaurant', 0, 0, ?, ?, ?, ?)
                """,
                (uid, payload.near.lat, payload.near.lng, now, now),
            )
            restaurants_out.append({"id": uid, "token": token})

        for _ in range(payload.customers):
            uid = f"cust_{uuid.uuid4().hex[:8]}"
            token = create_access_token(uid, "customer")
            conn.execute(
                """
                INSERT INTO users (id, role, capacity, active_orders, lat, lng, last_seen, created_at)
                VALUES (?, 'customer', 0, 0, ?, ?, ?, ?)
                """,
                (uid, payload.near.lat + 0.01, payload.near.lng + 0.01, now, now),
            )
            customers_out.append({"id": uid, "token": token})

    import os

    resp = {
        "riders": riders_out,
        "restaurants": restaurants_out,
        "customers": customers_out,
    }
    expected_key = os.getenv("ADMIN_BOOTSTRAP_KEY")
    if expected_key and x_admin_bootstrap_key == expected_key:
        admin_uid = f"admin_{uuid.uuid4().hex[:8]}"
        admin_token = create_access_token(admin_uid, "admin")
        resp["admin"] = {"id": admin_uid, "role": "admin", "token": admin_token}

    return resp


# ----------------- Orders (M2) -----------------
@app.post("/api/orders", status_code=201)
def create_order(
    payload: CreateOrderRequest,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    user: dict = Depends(require_roles("customer")),
):
    if not idempotency_key:
        raise HTTPException(
            status_code=400, detail="Idempotency-Key header is required"
        )

    rest_id = payload.restaurant_id or payload.restaurantId
    if not rest_id:
        raise HTTPException(status_code=400, detail="restaurant_id is required")

    if payload.total is not None:
        order_total = float(payload.total)
    elif payload.items:
        order_total = round(
            sum(item.price * item.quantity for item in payload.items), 2
        )
    else:
        raise HTTPException(
            status_code=400, detail="Either total or items is required"
        )

    now = time.time()
    with get_db() as conn:
        # Per-customer idempotency check
        existing = conn.execute(
            "SELECT * FROM orders WHERE customer_id = ? AND idempotency_key = ?",
            (user["id"], idempotency_key),
        ).fetchone()
        if existing:
            return dict(existing)

        restaurant = conn.execute(
            "SELECT id, lat, lng FROM users WHERE id = ? AND role = 'restaurant'",
            (rest_id,),
        ).fetchone()
        if not restaurant:
            raise HTTPException(status_code=404, detail="Restaurant not found")

        customer = conn.execute(
            "SELECT lat, lng FROM users WHERE id = ?", (user["id"],)
        ).fetchone()

        pickup_lat = (
            payload.pickup_lat if payload.pickup_lat is not None else restaurant["lat"]
        )
        pickup_lng = (
            payload.pickup_lng if payload.pickup_lng is not None else restaurant["lng"]
        )
        drop_lat = (
            payload.drop_lat
            if payload.drop_lat is not None
            else (
                customer["lat"]
                if customer and customer["lat"] is not None
                else pickup_lat + 0.01
            )
        )
        drop_lng = (
            payload.drop_lng
            if payload.drop_lng is not None
            else (
                customer["lng"]
                if customer and customer["lng"] is not None
                else pickup_lng + 0.01
            )
        )

        order_id = f"ord_{uuid.uuid4().hex[:12]}"
        cur = conn.execute(
            """
            INSERT INTO orders (
                id, idempotency_key, customer_id, restaurant_id, rider_id,
                status, total, pickup_lat, pickup_lng, drop_lat, drop_lng,
                payment_status, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, NULL, 'PLACED', ?, ?, ?, ?, ?, 'PENDING', ?, ?)
            ON CONFLICT(customer_id, idempotency_key) DO NOTHING
            """,
            (
                order_id,
                idempotency_key,
                user["id"],
                rest_id,
                order_total,
                pickup_lat,
                pickup_lng,
                drop_lat,
                drop_lng,
                now,
                now,
            ),
        )

        if cur.rowcount == 0:
            existing = conn.execute(
                "SELECT * FROM orders WHERE customer_id = ? AND idempotency_key = ?",
                (user["id"], idempotency_key),
            ).fetchone()
            return dict(existing)

        created = conn.execute(
            "SELECT * FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        return dict(created)

@app.get("/api/orders/{order_id}")
def get_order(order_id: str, user: dict = Depends(get_current_user)):
    with get_db() as conn:
        order = conn.execute(
            "SELECT * FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")
        assert_order_access(order, user)
        return dict(order)


@app.post("/api/orders/{order_id}/status")
async def update_order_status(
    order_id: str,
    payload: UpdateStatusRequest,
    user: dict = Depends(require_roles("restaurant", "rider", "customer")),
):
    new_status = payload.status.upper()
    now = time.time()
    should_dispatch = False

    with get_db() as conn:
        order = conn.execute(
            "SELECT * FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")

        assert_order_access(order, user)

        if not is_valid_transition(order["status"], new_status):
            raise HTTPException(
                status_code=400,
                detail=f"Invalid transition from {order['status']} to {new_status}",
            )

        # 2. Strict role-based state transition rules
        role = user["role"]
        if role == "customer":
            if new_status != "CANCELLED" or order["status"] not in {"PLACED", "ACCEPTED"}:
                raise HTTPException(
                    status_code=403,
                    detail="Customers can only cancel orders in PLACED or ACCEPTED status",
                )
        elif role == "restaurant":
            if new_status not in {"ACCEPTED", "READY", "CANCELLED"}:
                raise HTTPException(
                    status_code=403,
                    detail="Restaurants can only set status to ACCEPTED, READY, or CANCELLED",
                )
        elif role == "rider":
            if new_status not in {"PICKED_UP", "DELIVERED"}:
                raise HTTPException(
                    status_code=403,
                    detail="Riders can only set status to PICKED_UP or DELIVERED",
                )
            if not order["rider_id"] or order["rider_id"] != user["id"]:
                raise HTTPException(
                    status_code=403,
                    detail="Only the assigned rider can mark PICKED_UP or DELIVERED",
                )

        if new_status == "ACCEPTED" and order["payment_status"] != "SUCCEEDED":
            raise HTTPException(
                status_code=400,
                detail="Order cannot be accepted before payment succeeds",
            )

        cur = conn.execute(
            "UPDATE orders SET status = ?, updated_at = ? WHERE id = ? AND status = ?",
            (new_status, now, order_id, order["status"]),
        )

        if new_status == "CANCELLED":
            conn.execute(
                "UPDATE offers SET status = 'EXPIRED' WHERE order_id = ? AND status = 'PENDING'",
                (order_id,),
            )

        if cur.rowcount == 0:
            raise HTTPException(
                status_code=409,
                detail="Order status changed concurrently; please retry",
            )

        # Release rider capacity on DELIVERED or CANCELLED
        if new_status in {"DELIVERED", "CANCELLED"} and order["rider_id"]:
            conn.execute(
                """
                UPDATE users
                SET active_orders = CASE WHEN active_orders > 0 THEN active_orders - 1 ELSE 0 END
                WHERE id = ?
                """,
                (order["rider_id"],),
            )

        if new_status == "READY" and order["rider_id"] is None:
            should_dispatch = True

        updated = conn.execute(
            "SELECT * FROM orders WHERE id = ?", (order_id,)
        ).fetchone()

    if should_dispatch:
        await enqueue_order_for_dispatch(order_id)

    return dict(updated)


# ----------------- Rider Location & Offers (M3 & M4) -----------------
@app.post("/api/riders/{rider_id}/location")
def update_rider_location(
    rider_id: str,
    payload: RiderLocationRequest,
    user: dict = Depends(require_roles("rider")),
):
    if user["role"] != "admin" and user["id"] != rider_id:
        raise HTTPException(status_code=403, detail="Cannot update another rider")

    now = time.time()
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE users SET lat = ?, lng = ?, last_seen = ? WHERE id = ? AND role = 'rider'",
            (payload.lat, payload.lng, now, rider_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Rider not found")
    return {"rider_id": rider_id, "lat": payload.lat, "lng": payload.lng, "last_seen": now}


@app.get("/api/riders/{rider_id}/offers")
def get_rider_offers(rider_id: str, user: dict = Depends(require_roles("rider"))):
    if user["role"] != "admin" and user["id"] != rider_id:
        raise HTTPException(status_code=403, detail="Cannot view another rider's offers")

    now = time.time()
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT id AS offer_id, order_id
            FROM offers
            WHERE rider_id = ? AND status = 'PENDING' AND expires_at > ?
            ORDER BY created_at ASC
            """,
            (rider_id, now),
        ).fetchall()
    return {"offers": [dict(r) for r in rows]}


@app.post("/api/riders/{rider_id}/offers/{offer_id}/accept")
def accept_offer(
    rider_id: str,
    offer_id: str,
    user: dict = Depends(require_roles("rider")),
):
    if user["role"] != "admin" and user["id"] != rider_id:
        raise HTTPException(status_code=403, detail="Cannot accept another rider's offer")

    now = time.time()
    with get_db() as conn:
        offer = conn.execute(
            "SELECT * FROM offers WHERE id = ? AND rider_id = ?",
            (offer_id, rider_id),
        ).fetchone()
        if not offer:
            raise HTTPException(status_code=404, detail="Offer not found")

        if offer["status"] != "PENDING":
            raise HTTPException(
                status_code=409, detail=f"Offer is already {offer['status']}"
            )
        if offer["expires_at"] <= now:
            conn.execute(
                "UPDATE offers SET status = 'EXPIRED' WHERE id = ?", (offer_id,)
            )
            raise HTTPException(status_code=409, detail="Offer has expired")

        order = conn.execute(
            "SELECT * FROM orders WHERE id = ?", (offer["order_id"],)
        ).fetchone()
        if not order or order["status"] != "READY":
            raise HTTPException(
                status_code=409, detail="Order is no longer available for dispatch"
            )
        if order["rider_id"] is not None:
            raise HTTPException(
                status_code=409, detail="Order already assigned to another rider"
            )

        rider = conn.execute(
            "SELECT capacity, active_orders, last_seen FROM users WHERE id = ?",
            (rider_id,),
        ).fetchone()


        # 1. Atomic offer claim + expiry check (transaction commit se pehle dobara check)
        offer_now = time.time()
        cur = conn.execute(
            """
            UPDATE offers
            SET status = 'ACCEPTED'
            WHERE id = ? AND rider_id = ? AND status = 'PENDING' AND expires_at > ?
            """,
            (offer_id, rider_id, offer_now),
        )
        if cur.rowcount == 0:
            raise HTTPException(
                status_code=409, detail="Offer has expired or is no longer pending"
            )

        # 2. Atomic capacity increment (Accept itself acts as a heartbeat)
        cur = conn.execute(
            "UPDATE users SET active_orders = active_orders + 1, last_seen = ? WHERE id = ? AND active_orders < capacity",
            (offer_now, rider_id),
        )

        if cur.rowcount == 0:
            raise HTTPException(
                status_code=409, detail="Rider has reached maximum capacity"
            )

        # 3. Atomic order assignment + READY status check (cancel race fix)
        cur = conn.execute(
            """
            UPDATE orders
            SET rider_id = ?, updated_at = ?
            WHERE id = ? AND rider_id IS NULL AND status = 'READY'
            """,
            (rider_id, offer_now, offer["order_id"]),
        )
        if cur.rowcount == 0:
            raise HTTPException(
                status_code=409, detail="Order already assigned or no longer READY"
            )

        # 4. Baaki pending offers ko reject karo
        conn.execute(
            """
            UPDATE offers SET status = 'REJECTED'
            WHERE order_id = ? AND id != ? AND status = 'PENDING'
            """,
            (offer["order_id"], offer_id),
        )

    return {
        "status": "assigned",
        "order_id": offer["order_id"],
        "rider_id": rider_id,
        "offer_id": offer_id,
    }



# ----------------- Live Tracking SSE (M5) -----------------
@app.get("/api/orders/{order_id}/track")
async def track_order_sse(
    order_id: str,
    request: Request,
    token: Optional[str] = Query(None),
    authorization: Optional[str] = Header(None),
):
    raw_token = None
    if authorization and authorization.startswith("Bearer "):
        raw_token = authorization.split(" ", 1)[1].strip()
    elif token:
        raw_token = token.strip()

    if not raw_token:
        raise HTTPException(status_code=401, detail="Missing authentication token")

    
    user = decode_access_token(raw_token)  

    with get_db() as conn:
        initial_order = conn.execute(
            "SELECT * FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        if not initial_order:
            raise HTTPException(status_code=404, detail="Order not found")
        assert_order_access(initial_order, user)

    def _read_track_payload():
        with get_db() as conn:
            order = conn.execute(
                "SELECT * FROM orders WHERE id = ?", (order_id,)
            ).fetchone()
            if not order:
                return None, None
            payload = {
                "order_id": order["id"],
                "status": order["status"],
                "rider_id": order["rider_id"],
                "lat": None,
                "lng": None,
                "eta_minutes": None,
                "timestamp": time.time(),
            }
            if order["rider_id"]:
                rider = conn.execute(
                    "SELECT lat, lng, last_seen FROM users WHERE id = ?",
                    (order["rider_id"],),
                ).fetchone()
                if rider and rider["lat"] is not None and rider["lng"] is not None:
                    if order["status"] == "PICKED_UP":
                        dist = haversine_km(
                            rider["lat"],
                            rider["lng"],
                            order["drop_lat"],
                            order["drop_lng"],
                        )
                    else:
                        dist = haversine_km(
                            rider["lat"],
                            rider["lng"],
                            order["pickup_lat"],
                            order["pickup_lng"],
                        ) + haversine_km(
                            order["pickup_lat"],
                            order["pickup_lng"],
                            order["drop_lat"],
                            order["drop_lng"],
                        )
                    payload["lat"] = rider["lat"]
                    payload["lng"] = rider["lng"]
                    payload["eta_minutes"] = estimate_eta_minutes(dist)
                    payload["rider_online"] = (
                        rider["last_seen"] is not None
                        and (time.time() - rider["last_seen"]) <= RIDER_OFFLINE_SECONDS
                    )
            return order["status"], payload

    async def event_stream():
        while True:
            if await request.is_disconnected():
                return
            status, payload = await asyncio.to_thread(_read_track_payload)
            if payload is None:
                yield f"event: error\ndata: {json.dumps({'error': 'Order not found'})}\n\n"
                return
            yield f"data: {json.dumps(payload)}\n\n"
            if status in {"DELIVERED", "CANCELLED"}:
                return
            await asyncio.sleep(2.0)

    return StreamingResponse(event_stream(), media_type="text/event-stream")


# ----------------- Payment Webhook (M6) -----------------
@app.post("/api/payments/webhook")
async def payment_webhook(
    request: Request, x_signature: Optional[str] = Header(None, alias="X-Signature")
):
    if not x_signature:
        raise HTTPException(status_code=401, detail="Missing X-Signature header")

    raw_body = await request.body()
    parts = {}
    for item in x_signature.split(","):
        if "=" in item:
            k, v = item.strip().split("=", 1)
            parts[k] = v

    ts_str = parts.get("t")
    sig_v1 = parts.get("v1")
    if not ts_str or not sig_v1:
        raise HTTPException(status_code=401, detail="Malformed X-Signature header")

    try:
        ts = int(ts_str)
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid signature timestamp")

    now = time.time()
    if abs(now - ts) > WEBHOOK_TOLERANCE_SECONDS:
        raise HTTPException(status_code=401, detail="Webhook timestamp expired")

    signed_payload = f"{ts_str}.".encode("utf-8") + raw_body
    expected_sig = hmac.new(
        PAYMENT_WEBHOOK_SECRET.encode("utf-8"), signed_payload, hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(expected_sig, sig_v1):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    try:
        data = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    event_id = data.get("id")
    event_type = data.get("type")
    order_id = data.get("data", {}).get("order_id")
    amount = data.get("data", {}).get("amount")

    if not event_id or not order_id:
        raise HTTPException(status_code=400, detail="Missing event id or order_id")

    with get_db() as conn:
        seen = conn.execute(
            "SELECT event_id FROM processed_webhooks WHERE event_id = ?", (event_id,)
        ).fetchone()
        if seen:
            return {"status": "duplicate_ignored", "event_id": event_id}

        order = conn.execute(
            "SELECT id, total FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")

        if event_type == "payment.succeeded":
            if amount is None or isinstance(amount, bool):
                raise HTTPException(
                    status_code=400, detail="Missing or invalid payment amount"
                )
            try:
                amt = Decimal(str(amount))
                order_total = Decimal(str(order["total"]))
            except (InvalidOperation, TypeError, ValueError):
                raise HTTPException(
                    status_code=400, detail="Invalid payment amount format"
                )

            if not amt.is_finite() or amt <= 0:
                raise HTTPException(
                    status_code=400, detail="Payment amount must be a positive finite number"
                )

            matches_rupees = abs(amt - order_total) <= Decimal("0.01")
            matches_paise = abs(amt - (order_total * Decimal("100"))) <= Decimal("1")
            if not (matches_rupees or matches_paise):
                raise HTTPException(
                    status_code=400,
                    detail="Webhook payment amount does not match order total",
                )

        if event_type != "payment.succeeded":
            return {"status": "ignored", "event_id": event_id, "reason": "unsupported_event_type"}

        cur = conn.execute(
            "INSERT INTO processed_webhooks (event_id, processed_at) VALUES (?, ?) ON CONFLICT(event_id) DO NOTHING",
            (event_id, now),
        )
        if cur.rowcount == 0:
            return {"status": "duplicate_ignored", "event_id": event_id}

        if event_type == "payment.succeeded":
            conn.execute(
                """
                UPDATE orders
                SET payment_status = 'SUCCEEDED', updated_at = ?
                WHERE id = ?
                """,
                (now, order_id),
            )

    return {"status": "processed", "event_id": event_id, "order_id": order_id}

# ----------------- Grounded AI Support (M7) -----------------
def _tool_get_order_snapshot(order_id: str) -> Optional[dict]:
    with get_db() as conn:
        order = conn.execute(
            "SELECT * FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        if not order:
            return None
        snapshot = dict(order)
        if order["rider_id"]:
            rider = conn.execute(
                "SELECT lat, lng, last_seen FROM users WHERE id = ?",
                (order["rider_id"],),
            ).fetchone()
            if rider:
                snapshot["rider"] = dict(rider)
        return snapshot


def _tool_check_rider_location(snapshot: dict) -> dict:
    rider_info = snapshot.get("rider")
    if not rider_info or rider_info.get("lat") is None:
        return {"online": False, "eta": "N/A", "note": "No rider location available"}
    online = (
        rider_info.get("last_seen") is not None
        and (time.time() - rider_info["last_seen"]) <= RIDER_OFFLINE_SECONDS
    )
    if snapshot["status"] == "PICKED_UP":
        dist = haversine_km(
            rider_info["lat"],
            rider_info["lng"],
            snapshot["drop_lat"],
            snapshot["drop_lng"],
        )
    else:
        dist = haversine_km(
            rider_info["lat"],
            rider_info["lng"],
            snapshot["pickup_lat"],
            snapshot["pickup_lng"],
        ) + haversine_km(
            snapshot["pickup_lat"],
            snapshot["pickup_lng"],
            snapshot["drop_lat"],
            snapshot["drop_lng"],
        )
    return {
        "online": online,
        "lat": rider_info["lat"],
        "lng": rider_info["lng"],
        "eta": f"{estimate_eta_minutes(dist)} mins",
    }


def _tool_check_payment_status(snapshot: dict) -> dict:
    return {
        "payment_status": snapshot["payment_status"],
        "total": snapshot["total"],
    }

SUPPORT_RATE_LIMIT_MAX = 10      # max requests
SUPPORT_RATE_LIMIT_WINDOW = 60   # per 60 seconds
_support_rate_buckets: dict[str, list[float]] = defaultdict(list)
_support_rate_lock = threading.Lock()


def _enforce_support_rate_limit(user_id: str) -> None:
    now = time.time()
    cutoff = now - SUPPORT_RATE_LIMIT_WINDOW
    with _support_rate_lock:
        timestamps = [t for t in _support_rate_buckets[user_id] if t > cutoff]
        if len(timestamps) >= SUPPORT_RATE_LIMIT_MAX:
            retry_after = max(1, int(SUPPORT_RATE_LIMIT_WINDOW - (now - timestamps[0])))
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded ({SUPPORT_RATE_LIMIT_MAX} requests/{SUPPORT_RATE_LIMIT_WINDOW}s). Try again in {retry_after}s.",
                headers={"Retry-After": str(retry_after)},
            )
        timestamps.append(now)
        _support_rate_buckets[user_id] = timestamps

@app.post("/api/support/ask")
def support_ask(payload: SupportAskRequest, user: dict = Depends(get_current_user)):
    _enforce_support_rate_limit(str(user.get("sub") or user.get("id") or "anonymous"))
    tools_called = ["get_order_snapshot"]
    snapshot = _tool_get_order_snapshot(payload.order_id)
    if not snapshot:
        raise HTTPException(status_code=404, detail="Order not found")

    assert_order_access(snapshot, user)

    now = time.time()
    q = payload.question.lower()
    order_status = snapshot["status"]
    rider_info = snapshot.get("rider")
    age_mins = int((now - snapshot["created_at"]) // 60)

    delay_reason = "ON_TIME"
    if order_status == "PLACED" and snapshot["payment_status"] != "SUCCEEDED":
        delay_reason = "AWAITING_PAYMENT"
    elif order_status == "PLACED" and age_mins > 5:
        delay_reason = "RESTAURANT_CONFIRMATION_DELAY"
    elif order_status == "ACCEPTED" and age_mins > 20:
        delay_reason = "KITCHEN_PREP_DELAY"
    elif order_status == "READY" and not snapshot["rider_id"]:
        delay_reason = "NO_RIDER_ASSIGNED_YET"
    elif rider_info and (
        rider_info["last_seen"] is None
        or (now - rider_info["last_seen"]) > RIDER_OFFLINE_SECONDS
    ):
        delay_reason = "RIDER_OFFLINE_OR_STALE_PING"

    parts = [
        f"Your order {snapshot['id']} is currently '{order_status}' "
        f"(payment: {snapshot['payment_status']})."
    ]
    eta_text = "N/A"

    if any(w in q for w in ["pay", "payment", "refund", "money", "charge", "paid"]):
        tools_called.append("check_payment_status")
        pay = _tool_check_payment_status(snapshot)
        parts.append(f"Total amount: ₹{pay['total']}.")

    if order_status in {"DELIVERED", "CANCELLED"}:
        parts.append(
            f"This order is already {order_status.lower()}, so no active ETA applies."
        )
    elif any(
        w in q for w in ["where", "rider", "eta", "late", "delay", "time", "long", "track"]
    ):
        tools_called.append("check_rider_location")
        loc = _tool_check_rider_location(snapshot)
        eta_text = loc["eta"]
        if snapshot["rider_id"]:
            status_word = "online" if loc["online"] else "offline/stale"
            parts.append(
                f"Rider {snapshot['rider_id']} is {status_word} with an estimated ETA of {eta_text}."
            )
        else:
            parts.append("No rider has been assigned yet.")

    if delay_reason == "ON_TIME":
        if any(w in q for w in ["late", "delay", "slow", "why"]):
            parts.append("Your order is currently on time; no delay has been detected.")
    else:
        parts.append(f"Detected ops delay reason: {delay_reason}.")

    answer = " ".join(parts)
    mode = "deterministic_fallback"

    # Real Gemini function-calling (if GEMINI_API_KEY is configured)
    if os.getenv("GEMINI_API_KEY", "").strip():
        ai_result = ask_support_agent(payload.order_id, payload.question)
        if ai_result.get("mode") == "gemini_function_calling" and ai_result.get("answer"):
            answer = ai_result["answer"]
            mode = "gemini_function_calling"
            for t in ai_result.get("tools_used", []):
                if t not in tools_called:
                    tools_called.append(t)

    return {
        "order_id": snapshot["id"],
        "question": payload.question,
        "status": order_status,
        "delay_reason": delay_reason,
        "eta": eta_text,
        "tools_called": tools_called,
        "answer": answer,
        "mode": mode,
        "grounded_data": {
            "payment_status": snapshot["payment_status"],
            "rider_id": snapshot["rider_id"],
            "age_minutes": age_mins,
        },
    }