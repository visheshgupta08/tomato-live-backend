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
        # 1. Seed 100 riders, 10 restaurants, 50 customers
        r = await client.post(
            "/api/eval/actors",
            json={
                "riders": NUM_RIDERS,
                "restaurants": 10,
                "customers": 50,
                "rider_capacity": 4,
            },
        )
        r.raise_for_status()
        actors = r.json()
        riders = actors["riders"]
        restaurants = actors["restaurants"]
        customers = actors["customers"]
        print(f"[1/4] Seeded {len(riders)} riders, {len(restaurants)} restaurants, {len(customers)} customers")

        # 2. Create 300 orders concurrently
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
                return None
            order_id = ord_resp.json()["id"]

            # Pay via signed webhook
            wh_body = json.dumps(
                {
                    "id": f"evt_sim_{i}_{int(start)}",
                    "type": "payment.succeeded",
                    "data": {"order_id": order_id, "amount": 250.0},
                }
            ).encode("utf-8")
            wh_resp = await client.post(
                "/api/payments/webhook",
                content=wh_body,
                headers={
                    "Content-Type": "application/json",
                    "X-Signature": sign_webhook(wh_body),
                },
            )
            if wh_resp.status_code != 200:
                return None

            # Restaurant ACCEPTED -> READY
            rest_headers = {"Authorization": f"Bearer {rest['token']}"}
            await client.post(
                f"/api/orders/{order_id}/status",
                headers=rest_headers,
                json={"status": "ACCEPTED"},
            )
            await client.post(
                f"/api/orders/{order_id}/status",
                headers=rest_headers,
                json={"status": "READY"},
            )
            return order_id

        sem = asyncio.Semaphore(25)

        async def bounded_place(i: int):
            async with sem:
                return await place_pay_ready(i)

        order_ids = await asyncio.gather(*(bounded_place(i) for i in range(NUM_ORDERS)))
        created_count = sum(1 for oid in order_ids if oid)
        print(f"[2/4] Created, paid, and marked READY: {created_count}/{NUM_ORDERS} orders")

        # 3. Wait briefly for background dispatcher to assign offers
        await asyncio.sleep(3.0)

        # 4. Riders poll & accept offers
        accepted = 0

        async def accept_rider_offers(rider: dict):
            nonlocal accepted
            headers = {"Authorization": f"Bearer {rider['token']}"}
            resp = await client.get(f"/api/riders/{rider['id']}/offers", headers=headers)
            if resp.status_code != 200:
                return
            for offer in resp.json().get("offers", []):
                acc = await client.post(
                    f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
                    headers=headers,
                )
                if acc.status_code == 200:
                    accepted += 1

        await asyncio.gather(*(accept_rider_offers(rd) for rd in riders))
        elapsed = time.time() - start
        print(f"[3/4] Offers accepted by riders: {accepted}")
        print(f"[4/4] Simulation finished in {elapsed:.2f}s")


if __name__ == "__main__":
    asyncio.run(run_simulation())
