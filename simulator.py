import asyncio
import hashlib
import hmac
import json
import os
import time
import httpx

BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
WEBHOOK_SECRET = os.getenv("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test")
NUM_RIDERS = 100
NUM_ORDERS = 300
RIDER_CAPACITY = 2


def sign_webhook(body_bytes: bytes) -> str:
    ts = str(int(time.time()))
    signed_payload = f"{ts}.".encode("utf-8") + body_bytes
    sig = hmac.new(
        WEBHOOK_SECRET.encode("utf-8"), signed_payload, hashlib.sha256
    ).hexdigest()
    return f"t={ts},v1={sig}"


async def run_simulation():
    start = time.time()
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30.0) as client:
        r = await client.post(
            "/api/eval/actors",
            json={
                "riders": NUM_RIDERS,
                "restaurants": 10,
                "customers": 50,
                "rider_capacity": RIDER_CAPACITY,
            },
        )
        r.raise_for_status()
        actors = r.json()
        riders = actors["riders"]
        restaurants = actors["restaurants"]
        customers = actors["customers"]
        print(f"[1/4] Seeded {len(riders)} riders (cap={RIDER_CAPACITY}), {len(restaurants)} restaurants, {len(customers)} customers")

        order_map = {}

        async def place_pay_ready(i: int):
            cust = customers[i % len(customers)]
            rest = restaurants[i % len(restaurants)]
            ord_resp = await client.post(
                "/api/orders",
                headers={
                    "Authorization": f"Bearer {cust['token']}",
                    "Idempotency-Key": f"sim-order-{i}-{int(start)}",
                },
                json={"restaurant_id": rest["id"], "total": 250.0},
            )
            if ord_resp.status_code != 201:
                return
            oid = ord_resp.json()["id"]
            order_map[oid] = cust["token"]

            wh_body = json.dumps(
                {
                    "id": f"evt_sim_{i}_{int(start)}",
                    "type": "payment.succeeded",
                    "data": {"order_id": oid, "amount": 250.0},
                }
            ).encode("utf-8")
            await client.post(
                "/api/payments/webhook",
                content=wh_body,
                headers={"Content-Type": "application/json", "X-Signature": sign_webhook(wh_body)},
            )
            rest_h = {"Authorization": f"Bearer {rest['token']}"}
            await client.post(f"/api/orders/{oid}/status", headers=rest_h, json={"status": "ACCEPTED"})
            await client.post(f"/api/orders/{oid}/status", headers=rest_h, json={"status": "READY"})

        sem = asyncio.Semaphore(25)
        async def bounded_place(i):
            async with sem:
                await place_pay_ready(i)

        await asyncio.gather(*(bounded_place(i) for i in range(NUM_ORDERS)))
        print(f"[2/4] Created/paid/READY: {len(order_map)}/{NUM_ORDERS} orders")

        accepted_orders: dict[str, str] = {}
        rider_active: dict[str, int] = {rd["id"]: 0 for rd in riders}
        double_accept_errors = 0
        capacity_violations = 0
        delivered = 0

        async def rider_tick(rd: dict, lat_offset: float):
            nonlocal double_accept_errors, capacity_violations, delivered
            headers = {"Authorization": f"Bearer {rd['token']}"}
            # Location ping
            await client.post(
                f"/api/riders/{rd['id']}/location",
                headers=headers,
                json={"lat": 28.6139 + lat_offset, "lng": 77.2090 + lat_offset},
            )
            # Poll & accept
            resp = await client.get(f"/api/riders/{rd['id']}/offers", headers=headers)
            if resp.status_code == 200:
                for off in resp.json().get("offers", []):
                    acc = await client.post(
                        f"/api/riders/{rd['id']}/offers/{off['offer_id']}/accept",
                        headers=headers,
                    )
                    if acc.status_code == 200:
                        oid = off["order_id"]
                        if oid in accepted_orders and accepted_orders[oid] != rd["id"]:
                            double_accept_errors += 1
                        accepted_orders[oid] = rd["id"]
                        rider_active[rd["id"]] += 1
                        if rider_active[rd["id"]] > RIDER_CAPACITY:
                            capacity_violations += 1
                        # Pickup & deliver to free capacity
                        await client.post(f"/api/orders/{oid}/status", headers=headers, json={"status": "PICKED_UP"})
                        deliv = await client.post(f"/api/orders/{oid}/status", headers=headers, json={"status": "DELIVERED"})
                        if deliv.status_code == 200:
                            rider_active[rd["id"]] -= 1
                            delivered += 1

        # Run 3 rounds (5s apart) to drain queue
        for rnd in range(3):
            await asyncio.sleep(3.0)
            await asyncio.gather(*(rider_tick(rd, rnd * 0.0005) for rd in riders))
            print(f"[3/4] Round {rnd + 1}: delivered={delivered}, unique_accepted={len(accepted_orders)}")

        elapsed = time.time() - start
        print(f"[4/4] Done in {elapsed:.2f}s | double_accept={double_accept_errors} | capacity_violations={capacity_violations}")
        assert double_accept_errors == 0, "Double accept detected!"
        assert capacity_violations == 0, "Rider capacity exceeded!"


if __name__ == "__main__":
    asyncio.run(run_simulation())
