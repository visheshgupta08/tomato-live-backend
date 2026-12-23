import hashlib
import hmac
import json
import time
from fastapi.testclient import TestClient
from app.main import app
from app.config import PAYMENT_WEBHOOK_SECRET
import concurrent.futures


def _sign(body: bytes) -> str:
    ts = str(int(time.time()))
    sig = hmac.new(
        PAYMENT_WEBHOOK_SECRET.encode("utf-8"),
        f"{ts}.".encode("utf-8") + body,
        hashlib.sha256,
    ).hexdigest()
    return f"t={ts},v1={sig}"


def test_illegal_transition_and_ai_tools(monkeypatch):
    monkeypatch.setenv("ADMIN_BOOTSTRAP_KEY", "test-admin-key")
    with TestClient(app) as client:
        actors = client.post(
            "/api/eval/actors",
            headers={"X-Admin-Bootstrap-Key": "test-admin-key"},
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
        assert "PLACED" in ai_eta.json()["answer"]
        assert ai_eta.status_code == 200
        assert "check_rider_location" in ai_eta.json()["tools_called"]



def test_accept_offer_capacity_race():
    with TestClient(app) as client:
        from app.database import get_db

        actors = client.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 1, "customers": 1, "rider_capacity": 1},
        ).json()
        rider = actors["riders"][0]
        rest = actors["restaurants"][0]
        cust = actors["customers"][0]

        def create_ready_order(idx):
            o = client.post(
                "/api/orders",
                headers={
                    "Authorization": f"Bearer {cust['token']}",
                    "Idempotency-Key": f"race-{idx}-{time.time()}",
                },
                json={"restaurant_id": rest["id"], "total": 100.0},
            ).json()
            oid = o["id"]
            body = json.dumps({
                "id": f"evt_race_{idx}_{int(time.time() * 1000)}",
                "type": "payment.succeeded",
                "data": {"order_id": oid, "amount": 100.0},
            }).encode("utf-8")
            client.post(
                "/api/payments/webhook",
                content=body,
                headers={"Content-Type": "application/json", "X-Signature": _sign(body)},
            )
            rh = {"Authorization": f"Bearer {rest['token']}"}
            client.post(f"/api/orders/{oid}/status", headers=rh, json={"status": "ACCEPTED"})
            client.post(f"/api/orders/{oid}/status", headers=rh, json={"status": "READY"})
            return oid

        oid1 = create_ready_order(1)
        oid2 = create_ready_order(2)

        # Background worker ke offer banne ka wait nahi, seedha 2 PENDING offers DB mein insert karo
        now = time.time()
        off1 = f"off_race_1_{int(now * 1000)}"
        off2 = f"off_race_2_{int(now * 1000)}"

        with get_db() as conn:
            conn.execute(
                "UPDATE offers SET status = 'EXPIRED' WHERE order_id IN (?, ?) AND status = 'PENDING'",
                (oid1, oid2),
            )
            conn.execute(
                """
                INSERT INTO offers (id, order_id, rider_id, status, created_at, expires_at)
                VALUES (?, ?, ?, 'PENDING', ?, ?)
                """,
                (off1, oid1, rider["id"], now, now + 30.0),
            )
            conn.execute(
                """
                INSERT INTO offers (id, order_id, rider_id, status, created_at, expires_at)
                VALUES (?, ?, ?, 'PENDING', ?, ?)
                """,
                (off2, oid2, rider["id"], now, now + 30.0),
            )


        # Dono offers ek saath accept karo (capacity = 1) -> ek 200, ek 409 aana hi chahiye
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            f1 = ex.submit(
                client.post,
                f"/api/riders/{rider['id']}/offers/{off1}/accept",
                headers={"Authorization": f"Bearer {rider['token']}"},
            )
            f2 = ex.submit(
                client.post,
                f"/api/riders/{rider['id']}/offers/{off2}/accept",
                headers={"Authorization": f"Bearer {rider['token']}"},
            )
            codes = sorted([f1.result().status_code, f2.result().status_code])
            assert codes == [200, 409], f"Expected [200, 409], got {codes}"
