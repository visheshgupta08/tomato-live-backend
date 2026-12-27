import math
import time
import uuid
from typing import Optional
from app.config import (
    DISPATCH_RADIUS_KM,
    OFFER_TIMEOUT_SECONDS,
    RIDER_OFFLINE_SECONDS,
)
from app.database import get_db

# Legal order state transitions
ALLOWED_TRANSITIONS = {
    "PLACED": {"ACCEPTED", "CANCELLED"},
    "ACCEPTED": {"READY", "CANCELLED"},
    "READY": {"PICKED_UP", "CANCELLED"},
    "PICKED_UP": {"DELIVERED"},
    "DELIVERED": set(),
    "CANCELLED": set(),
}


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Calculate distance in km between two lat/lng points."""
    r = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    )
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def estimate_eta_minutes(distance_km: float, avg_speed_kmph: float = 25.0) -> int:
    """Estimate realistic delivery ETA in minutes (minimum 2 mins)."""
    if distance_km <= 0.1:
        return 2
    minutes = (distance_km / avg_speed_kmph) * 60.0 + 3.0  # +3 min buffer
    return max(2, int(round(minutes)))


def is_valid_transition(current_status: str, new_status: str) -> bool:
    return new_status in ALLOWED_TRANSITIONS.get(current_status, set())


def find_nearest_available_rider(
    conn, pickup_lat: float, pickup_lng: float, exclude_rider_ids: set
) -> Optional[dict]:
    """Find nearest online rider with spare capacity (active + pending < capacity)."""
    now = time.time()
    cutoff = now - RIDER_OFFLINE_SECONDS

    # SQL bounding box pre-filter (approx. 1 deg latitude ~ 111 km)
    lat_delta = DISPATCH_RADIUS_KM / 111.0
    cos_lat = max(abs(math.cos(math.radians(pickup_lat))), 0.01)
    lng_delta = DISPATCH_RADIUS_KM / (111.0 * cos_lat)

    min_lat, max_lat = pickup_lat - lat_delta, pickup_lat + lat_delta
    min_lng, max_lng = pickup_lng - lng_delta, pickup_lng + lng_delta

    rows = conn.execute(
        """
        SELECT
            u.id,
            u.capacity,
            u.active_orders,
            u.lat,
            u.lng,
            u.last_seen,
            (
                SELECT COUNT(*)
                FROM offers o
                WHERE o.rider_id = u.id
                  AND o.status = 'PENDING'
                  AND o.expires_at > ?
            ) AS pending_offers
        FROM users u
        WHERE u.role = 'rider'
          AND u.active_orders < u.capacity
          AND u.last_seen IS NOT NULL
          AND u.last_seen >= ?
          AND u.lat BETWEEN ? AND ?
          AND u.lng BETWEEN ? AND ?
        """,
        (now, cutoff, min_lat, max_lat, min_lng, max_lng),
    ).fetchall()

    best_rider = None
    best_dist = float("inf")

    for r in rows:
        if r["id"] in exclude_rider_ids:
            continue
        if (r["active_orders"] + r["pending_offers"]) >= r["capacity"]:
            continue
        dist = haversine_km(pickup_lat, pickup_lng, r["lat"], r["lng"])
        if dist <= DISPATCH_RADIUS_KM and dist < best_dist:
            best_dist = dist
            best_rider = dict(r)
            best_rider["distance_km"] = dist

    return best_rider


def create_offer_for_order(order_id: str) -> Optional[dict]:
    """Atomically create a 30s offer for the nearest eligible rider."""
    now = time.time()
    with get_db() as conn:
        order = conn.execute(
            "SELECT * FROM orders WHERE id = ?", (order_id,)
        ).fetchone()
        if not order or order["status"] != "READY" or order["rider_id"] is not None:
            return None

        # Ek hi query mein pending check + excluded riders dono
        recent_cutoff = now - 120.0
        rows = conn.execute(
            """
            SELECT id, order_id, rider_id, status, created_at, expires_at
            FROM offers
            WHERE order_id = ? AND (status = 'PENDING' OR created_at > ?)
            """,
            (order_id, recent_cutoff),
        ).fetchall()

        excluded = set()
        expired_ids = []
        for r in rows:
            if r["status"] == "PENDING" and r["expires_at"] > now:
                return dict(r)
            if r["status"] == "PENDING" and r["expires_at"] <= now:
                expired_ids.append(r["id"])
            if r["expires_at"] > now or r["created_at"] > recent_cutoff:
                excluded.add(r["rider_id"])

        if expired_ids:
            placeholders = ",".join("?" for _ in expired_ids)
            conn.execute(
                f"UPDATE offers SET status = 'EXPIRED' WHERE id IN ({placeholders})",
                tuple(expired_ids),
            )

        rider = find_nearest_available_rider(
            conn, order["pickup_lat"], order["pickup_lng"], excluded
        )
        if not rider:
            return None

        offer_id = f"off_{uuid.uuid4().hex[:12]}"
        expires_at = now + OFFER_TIMEOUT_SECONDS
        cur = conn.execute(
            """
            INSERT INTO offers (id, order_id, rider_id, status, created_at, expires_at)
            VALUES (?, ?, ?, 'PENDING', ?, ?)
            ON CONFLICT DO NOTHING
            """,
            (offer_id, order_id, rider["id"], now, expires_at),
        )
        if cur.rowcount == 0:
            existing = conn.execute(
                "SELECT * FROM offers WHERE order_id = ? AND status = 'PENDING'",
                (order_id,),
            ).fetchone()
            return dict(existing) if existing else None

        return {
            "id": offer_id,
            "order_id": order_id,
            "rider_id": rider["id"],
            "status": "PENDING",
            "expires_at": expires_at,
        }

def expire_stale_offers_and_redispatch() -> list[str]:
    """Expire timed-out offers AND find all unassigned READY orders with no live offer."""
    now = time.time()
    orders_to_retry = set()
    with get_db() as conn:
        # 1. Expire stale pending offers
        stale = conn.execute(
            """
            SELECT id, order_id FROM offers
            WHERE status = 'PENDING' AND expires_at <= ?
            """,
            (now,),
        ).fetchall()
        for row in stale:
            conn.execute(
                "UPDATE offers SET status = 'EXPIRED' WHERE id = ?", (row["id"],)
            )
            orders_to_retry.add(row["order_id"])

        # 2. Pick up ALL READY orders that have no rider and no active PENDING offer
        unassigned_ready = conn.execute(
            """
            SELECT o.id
            FROM orders o
            WHERE o.status = 'READY'
              AND o.rider_id IS NULL
              AND o.updated_at > ?
              AND NOT EXISTS (
                  SELECT 1 FROM offers f
                  WHERE f.order_id = o.id
                    AND f.status = 'PENDING'
                    AND f.expires_at > ?
              )
            LIMIT 100
            """,
            (now - 900, now),
        ).fetchall()
        for row in unassigned_ready:
            orders_to_retry.add(row["id"])

    return list(orders_to_retry)
