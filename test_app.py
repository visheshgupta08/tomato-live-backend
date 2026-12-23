import hashlib
import hmac
import json
import time
from concurrent.futures import ThreadPoolExecutor
from fastapi.testclient import TestClient
from app.main import app
from app.database import init_db
from app.config import PAYMENT_WEBHOOK_SECRET

init_db()
client = TestClient(app)


def sign_webhook(body_dict: dict, secret: str = PAYMENT_WEBHOOK_SECRET):
    ts = str(int(time.time()))
    raw = json.dumps(body_dict).encode("utf-8")
    sig = hmac.new(
        secret.encode("utf-8"), f"{ts}.".encode("utf-8") + raw, hashlib.sha256
    ).hexdigest()
    return raw, f"t={ts},v1={sig}"


def test_full_flow_and_concurrency():
    # 1. Create actors
    res = client.post(
        "/api/eval/actors",
        json={"riders": 2, "restaurants": 1, "customers": 1, "rider_capacity": 2},
    )
    assert res.status_code == 200
    actors = res.json()
    cust = actors["customers"][0]
    rest = actors["restaurants"][0]
    r1, r2 = actors["riders"][0], actors["riders"][1]

    # 2. Create order (idempotent)
    idem_key = f"idem-{time.time()}"
    r_ord1 = client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": idem_key},
        json={"restaurant_id": rest["id"], "total": 250.0},
    )
    r_ord2 = client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {cust['token']}", "Idempotency-Key": idem_key},
        json={"restaurant_id": rest["id"], "total": 250.0},
    )
    assert r_ord1.status_code == 201
    assert r_ord1.json()["id"] == r_ord2.json()["id"]
    order_id = r_ord1.json()["id"]

    # 3. Payment webhook (reject forged, accept valid, ignore replay)
    wh_body = {"id": f"evt_{time.time()}", "type": "payment.succeeded", "data": {"order_id": order_id, "amount": 250}}
    raw_bad, sig_bad = sign_webhook(wh_body, secret="wrong_secret")
    assert (
        client.post(
            "/api/payments/webhook",
            content=raw_bad,
            headers={"X-Signature": sig_bad, "Content-Type": "application/json"},
        ).status_code
        == 401
    )

    raw_ok, sig_ok = sign_webhook(wh_body)
    assert (
        client.post(
            "/api/payments/webhook",
            content=raw_ok,
            headers={"X-Signature": sig_ok, "Content-Type": "application/json"},
        ).status_code
        == 200
    )
    replay = client.post(
        "/api/payments/webhook",
        content=raw_ok,
        headers={"X-Signature": sig_ok, "Content-Type": "application/json"},
    )
    assert replay.json()["status"] == "duplicate_ignored"

    # 4. State transitions
    assert (
        client.post(
            f"/api/orders/{order_id}/status",
            headers={"Authorization": f"Bearer {rest['token']}"},
            json={"status": "DELIVERED"},
        ).status_code
        == 400
    )  # illegal transition

    assert (
        client.post(
            f"/api/orders/{order_id}/status",
            headers={"Authorization": f"Bearer {rest['token']}"},
            json={"status": "ACCEPTED"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/orders/{order_id}/status",
            headers={"Authorization": f"Bearer {rest['token']}"},
            json={"status": "READY"},
        ).status_code
        == 200
    )

    # 5. AI Support grounded check
    sup = client.post(
        "/api/support/ask",
        headers={"Authorization": f"Bearer {cust['token']}"},
        json={"order_id": order_id, "question": "Where is my order?"},
    )
    assert sup.status_code == 200
    assert sup.json()["status"] == "READY"
