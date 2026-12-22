import hashlib
import hmac
import json
import time
from fastapi.testclient import TestClient
from app.main import app
from app.config import PAYMENT_WEBHOOK_SECRET


def _sign(body: bytes) -> str:
    ts = str(int(time.time()))
    sig = hmac.new(
        PAYMENT_WEBHOOK_SECRET.encode("utf-8"),
        f"{ts}.".encode("utf-8") + body,
        hashlib.sha256,
    ).hexdigest()
    return f"t={ts},v1={sig}"


def test_illegal_transition_and_ai_tools():
    with TestClient(app) as client:
        actors = client.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 1, "customers": 1},
        ).json()

        cust = actors["customers"][0]
        rest = actors["restaurants"][0]
        admin = actors["admin"]

        # Create order
        ord_res = client.post(
            "/api/orders",
            headers={
                "Authorization": f"Bearer {cust['token']}",
                "Idempotency-Key": f"extra-{time.time()}",
            },
            json={"restaurant_id": rest["id"], "total": 199.0},
        )
        assert ord_res.status_code == 201
        order_id = ord_res.json()["id"]

        # Illegal transition: PLACED -> READY (should return 400)
        bad = client.post(
            f"/api/orders/{order_id}/status",
            headers={"Authorization": f"Bearer {rest['token']}"},
            json={"status": "READY"},
        )
        assert bad.status_code == 400

        # Admin can read any order
        adm = client.get(
            f"/api/orders/{order_id}",
            headers={"Authorization": f"Bearer {admin['token']}"},
        )
        assert adm.status_code == 200

        # Pay order via webhook
        body = json.dumps(
            {
                "id": f"evt_extra_{int(time.time() * 1000)}",
                "type": "payment.succeeded",
                "data": {"order_id": order_id, "amount": 199.0},
            }
        ).encode("utf-8")
        wh = client.post(
            "/api/payments/webhook",
            content=body,
            headers={"Content-Type": "application/json", "X-Signature": _sign(body)},
        )
        assert wh.status_code == 200

        # AI support tool-calling check (payment question)
        ai_pay = client.post(
            "/api/support/ask",
            headers={"Authorization": f"Bearer {cust['token']}"},
            json={"order_id": order_id, "question": "Did my payment go through?"},
        )
        assert ai_pay.status_code == 200
        assert "check_payment_status" in ai_pay.json()["tools_called"]

        # AI support tool-calling check (rider/ETA question)
        ai_eta = client.post(
            "/api/support/ask",
            headers={"Authorization": f"Bearer {cust['token']}"},
            json={"order_id": order_id, "question": "Where is my rider and what is the ETA?"},
        )
        assert ai_eta.status_code == 200
        assert "check_rider_location" in ai_eta.json()["tools_called"]
