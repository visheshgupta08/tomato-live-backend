import asyncio
import hashlib
import hmac
import json
import os
import random
import time
import httpx

BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
PAYMENT_WEBHOOK_SECRET = os.getenv("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test")
ADMIN_BOOTSTRAP_KEY = os.getenv("ADMIN_BOOTSTRAP_KEY", "test-admin-key")

NUM_RIDERS = 100
NUM_RESTAURANTS = 20
NUM_CUSTOMERS = 100
NUM_ORDERS = 300
RIDER_CAPACITY = 2  # 100 riders * 2 = 200 concurrent active slots
BASE_LAT = 28.6139
BASE_LNG = 77.2090

TRANSIENT_ERRORS = (
    httpx.ReadError,
    httpx.RemoteProtocolError,
    httpx.ConnectError,
    httpx.ReadTimeout,
)


def sign_webhook(body: bytes) -> str:
    ts = str(int(time.time()))
    sig = hmac.new(
        PAYMENT_WEBHOOK_SECRET.encode("utf-8"),
        f"{ts}.".encode("utf-8") + body,
        hashlib.sha256,
    ).hexdigest()
    return f"t={ts},v1={sig}"


async def send_location_ping(client: httpx.AsyncClient, rider: dict):
    """Har 5 second par rider ki location update bhejta hai taaki rider offline na ho."""
    headers = {"Authorization": f"Bearer {rider['token']}"}
    payload = {
        "lat": BASE_LAT + random.uniform(-0.005, 0.005),
        "lng": BASE_LNG + random.uniform(-0.005, 0.005),
    }
    try:
        await client.post(
            f"/api/riders/{rider['id']}/location",
            headers=headers,
            json=payload,
        )
    except TRANSIENT_ERRORS:
        pass


async def place_pay_ready(client: httpx.AsyncClient, i: int, cust: dict, rest: dict) -> str | None:
    # 1. Create order
    resp = await client.post(
        "/api/orders",
        headers={
            "Authorization": f"Bearer {cust['token']}",
            "Idempotency-Key": f"sim-{i}-{time.time()}",
        },
        json={"restaurant_id": rest["id"], "total": 250},
    )
    if resp.status_code not in (200, 201):
        print("FAIL", i, "CREATE", resp.status_code, resp.text[:200])
        return None
    oid = resp.json()["id"]

    # 2. Payment webhook
    body = json.dumps(
        {
            "id": f"evt_sim_{i}_{int(time.time() * 1000)}",
            "type": "payment.succeeded",
            "data": {"order_id": oid, "amount": 250},
        }
    ).encode("utf-8")
    wh = await client.post(
        "/api/payments/webhook",
        content=body,
        headers={"Content-Type": "application/json", "X-Signature": sign_webhook(body)},
    )
    if wh.status_code != 200:
        print("FAIL", i, "WEBHOOK", wh.status_code, wh.text[:200])
        return None

    # 3. ACCEPTED
    rh = {"Authorization": f"Bearer {rest['token']}"}
    acc = await client.post(
        f"/api/orders/{oid}/status",
        headers=rh,
        json={"status": "ACCEPTED"},
    )
    if acc.status_code != 200:
        print("FAIL", i, "ACCEPTED", acc.status_code, acc.text[:200])
        return None

    # 4. READY
    rdy = await client.post(
        f"/api/orders/{oid}/status",
        headers=rh,
        json={"status": "READY"},
    )
    if rdy.status_code != 200:
        print("FAIL", i, "READY", rdy.status_code, rdy.text[:200])
        return None

    return oid


async def rider_accept_only(
    client: httpx.AsyncClient, rider: dict, valid_order_set: set[str], duration_sec: float = 20.0
) -> list[dict]:
    """
    Phase 1: Har 5s par location ping bhejta hai aur pending offers SIRF ACCEPT karta hai.
    Deliver abhi nahi karta taaki concurrent capacity (max 2) asli mein test ho sake.
    """
    headers = {"Authorization": f"Bearer {rider['token']}"}
    accepted_items = []
    seen_order_ids = set()
    deadline = time.monotonic() + duration_sec
    last_ping = 0.0

    while time.monotonic() < deadline:
        now = time.monotonic()
        if now - last_ping >= 5.0:
            await send_location_ping(client, rider)
            last_ping = now

        try:
            offers_resp = await client.get(f"/api/riders/{rider['id']}/offers", headers=headers)
        except TRANSIENT_ERRORS:
            await asyncio.sleep(0.5)
            continue

        if offers_resp.status_code == 200:
            offers = offers_resp.json().get("offers", [])
            
            for off in offers:
                oid = off["order_id"]
                offer_id = off["offer_id"]
                if oid in seen_order_ids:
                    continue
                try:
                    acc = await client.post(
                        f"/api/riders/{rider['id']}/offers/{offer_id}/accept",
                        headers=headers,
                    )
                except TRANSIENT_ERRORS as e:
                    await asyncio.sleep(0.5)
                    continue

                if acc.status_code == 200:
                    seen_order_ids.add(oid)
                    accepted_items.append({"order_id": oid, "rider": rider})
        await asyncio.sleep(1.0)

    return accepted_items


async def deliver_order(client: httpx.AsyncClient, item: dict) -> str | None:
    """Phase 2: Accepted order ko PICKED_UP -> DELIVERED karta hai."""
    oid = item["order_id"]
    headers = {"Authorization": f"Bearer {item['rider']['token']}"}
    try:
        p = await client.post(
            f"/api/orders/{oid}/status",
            headers=headers,
            json={"status": "PICKED_UP"},
        )
        if p.status_code != 200:
            print("FAIL", oid, "PICKED_UP", p.status_code, p.text[:200])
            return None
        d = await client.post(
            f"/api/orders/{oid}/status",
            headers=headers,
            json={"status": "DELIVERED"},
        )
        if d.status_code != 200:
            print("FAIL", oid, "DELIVERED", d.status_code, d.text[:200])
            return None
        return oid
    except TRANSIENT_ERRORS:
        await asyncio.sleep(0.5)
        return None


async def main():
    t0 = time.perf_counter()
    limits = httpx.Limits(max_connections=300, max_keepalive_connections=100)
    async with httpx.AsyncClient(
        base_url=BASE_URL,
        timeout=httpx.Timeout(60.0, pool=120.0),
        limits=limits,
    ) as client:
        # Actors setup with rider_capacity = 2
        actors_resp = await client.post(
            "/api/eval/actors",
            headers={"X-Admin-Bootstrap-Key": ADMIN_BOOTSTRAP_KEY},
            json={
                "riders": NUM_RIDERS,
                "restaurants": NUM_RESTAURANTS,
                "customers": NUM_CUSTOMERS,
                "near": {"lat": BASE_LAT, "lng": BASE_LNG},
                "rider_capacity": RIDER_CAPACITY,
            },
        )
        assert actors_resp.status_code == 200, actors_resp.text
        actors = actors_resp.json()
        print("ACTORS KEYS:", list(actors.keys()))
        assert "admin" in actors, "admin token missing! Check ADMIN_BOOTSTRAP_KEY."

        riders = actors["riders"]
        restaurants = actors["restaurants"]
        customers = actors["customers"]
        admin = {"Authorization": f"Bearer {actors['admin']['token']}"}

        # Place, pay, ACCEPTED, READY for all orders
        order_ids = await asyncio.gather(
            *[
                place_pay_ready(
                    client,
                    i,
                    customers[i % len(customers)],
                    restaurants[i % len(restaurants)],
                )
                for i in range(NUM_ORDERS)
            ]
        )
        valid_order_ids = [oid for oid in order_ids if oid]
        valid_order_set = set(valid_order_ids)
        created_count = len(valid_order_ids)
        print(f"Created & READY orders: {created_count}/{NUM_ORDERS}")

        accepted_order_ids: set[str] = set()
        delivered_order_ids: set[str] = set()
        round_num = 1

        # Accept-only -> Capacity check -> Deliver
        while len(delivered_order_ids) < created_count and round_num <= 25:
            print(f"\n--- Round {round_num}: Accept-Only Phase (with 5s pings) ---")
            batch_results = await asyncio.gather(
                *[rider_accept_only(client, r, valid_order_set, duration_sec=20.0) for r in riders]
            )
            # Sirf naye/unique orders is batch mein rakho
            unique_batch: dict[str, dict] = {}
            for sublist in batch_results:
                for item in sublist:
                    oid = item["order_id"]
                    accepted_order_ids.add(oid)
                    if oid not in delivered_order_ids:
                        unique_batch[oid] = item
            accepted_batch = list(unique_batch.values())

            # Admin se har rider ke non-delivered (active) orders gino
            active_per_rider: dict[str, int] = {}
            for oid in valid_order_ids:
                try:
                    resp = await client.get(f"/api/orders/{oid}", headers=admin)
                    if resp.status_code != 200:
                        continue
                    o = resp.json()
                except TRANSIENT_ERRORS:
                    await asyncio.sleep(0.5)
                    continue
                if o.get("rider_id") and o.get("status") not in ("DELIVERED", "CANCELLED"):
                    rid = o["rider_id"]
                    active_per_rider[rid] = active_per_rider.get(rid, 0) + 1

            max_active = max(active_per_rider.values(), default=0)
            print(f"Round {round_num} -> accepted: {len(accepted_batch)}, max active on one rider: {max_active}")
            assert max_active <= RIDER_CAPACITY, (
                f"Capacity violated! Rider has {max_active} active orders (max {RIDER_CAPACITY})"
            )

            if not accepted_batch:
                print("No more offers accepted; stopping loop.")
                break

            print(f"--- Round {round_num}: Delivering {len(accepted_batch)} orders ---")
            del_results = await asyncio.gather(
                *[deliver_order(client, item) for item in accepted_batch]
            )
            for oid in del_results:
                if oid:
                    delivered_order_ids.add(oid)
            round_num += 1

        # Final server-side check (Render DB se asli delivered count)
        server_delivered = 0
        for oid in valid_order_ids:
            try:
                r = await client.get(f"/api/orders/{oid}", headers=admin)
                if r.status_code == 200 and r.json().get("status") == "DELIVERED":
                    server_delivered += 1
            except TRANSIENT_ERRORS:
                pass

        print(
            f"\nFINAL -> Created: {created_count} | "
            f"Accepted (unique): {len(accepted_order_ids)} | "
            f"Delivered (local): {len(delivered_order_ids)} | "
            f"Delivered (server DB): {server_delivered}"
        )
        assert server_delivered == created_count, (
            f"Mismatch! server_delivered={server_delivered}, created={created_count}"
        )
        print("SUCCESS: Zero capacity violations & all orders delivered!")
        print(f"Total elapsed: {time.perf_counter() - t0:.1f}s")



if __name__ == "__main__":
    asyncio.run(main())
