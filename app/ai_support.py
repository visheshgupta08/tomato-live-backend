import os
import time
from typing import Dict, Any, List
from app.database import get_db

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()


def _get_order_status(order_id: str) -> Dict[str, Any]:
    with get_db() as conn:
        order = conn.execute(
            "SELECT id, status, payment_status, rider_id, created_at, updated_at, total FROM orders WHERE id = ?",
            (order_id,),
        ).fetchone()
        if not order:
            return {"found": False, "error": "Order not found"}

        rider_info = None
        if order["rider_id"]:
            rider = conn.execute(
                "SELECT id, last_seen, lat, lng FROM users WHERE id = ?",
                (order["rider_id"],),
            ).fetchone()
            if rider:
                age = round(time.time() - rider["last_seen"], 1) if rider["last_seen"] else None
                rider_info = {
                    "rider_id": rider["id"],
                    "seconds_since_last_ping": age,
                    "is_offline": (age is None or age > 60.0),
                }

        return {
            "found": True,
            "order_id": order["id"],
            "status": order["status"],
            "payment_status": order["payment_status"],
            "assigned_rider": rider_info,
            "updated_at": order["updated_at"],
            "total": float(order["total"]),
        }


def _classify_delay_reason(order_id: str) -> Dict[str, Any]:
    data = _get_order_status(order_id)
    if not data.get("found"):
        return {"delay_reason": "ORDER_NOT_FOUND", "explanation": "Order does not exist."}

    status = data["status"]
    payment = data["payment_status"]
    rider = data["assigned_rider"]

    if payment != "SUCCEEDED":
        return {"delay_reason": "PAYMENT_PENDING", "explanation": "Order payment has not succeeded yet."}
    if status == "PLACED":
        return {"delay_reason": "RESTAURANT_CONFIRMATION_PENDING", "explanation": "Waiting for restaurant to accept the order."}
    if status == "ACCEPTED":
        return {"delay_reason": "FOOD_PREPARATION", "explanation": "Restaurant is still preparing the food."}
    if status == "READY" and not rider:
        return {"delay_reason": "NO_RIDER_ASSIGNED", "explanation": "Order is ready, waiting for an available rider to accept."}
    if rider and rider.get("is_offline"):
        return {"delay_reason": "RIDER_OFFLINE", "explanation": "Assigned rider has not sent a GPS ping in over 60 seconds."}
    if status == "PICKED_UP":
        return {"delay_reason": "IN_TRANSIT", "explanation": "Order is picked up and on the way to the customer."}
    if status == "DELIVERED":
        return {"delay_reason": "NOT_DELAYED", "explanation": "Order has already been delivered."}
    return {"delay_reason": "UNKNOWN", "explanation": f"Current status is {status}."}


def ask_support_agent(order_id: str, question: str) -> Dict[str, Any]:
    # Pre-fetch real DB state for grounding & safe fallback
    status_data = _get_order_status(order_id)
    delay_data = _classify_delay_reason(order_id)
    db_status = status_data.get("status", "UNKNOWN")

    if not GEMINI_API_KEY:
        return {
            "answer": f"Order {order_id} is currently {db_status}. {delay_data['explanation']}",
            "delay_reason": delay_data["delay_reason"],
            "tools_used": [],
            "mode": "deterministic_fallback",
            "data": status_data,
        }

    called_tools: List[str] = []

    # Bind tools strictly to the authorized order_id (prevents prompt injection)
    def get_order_status() -> Dict[str, Any]:
        """Get real-time status of the customer's authorized order."""
        called_tools.append("get_order_status")
        return _get_order_status(order_id)

    def classify_delay_reason() -> Dict[str, Any]:
        """Classify the delay reason of the customer's authorized order."""
        called_tools.append("classify_delay_reason")
        return _classify_delay_reason(order_id)

    try:
        from google import genai
        from google.genai import types

        client = genai.Client(
            api_key=GEMINI_API_KEY,
            http_options=types.HttpOptions(timeout=8000),  # 8s timeout
        )
        system_prompt = (
            "You are Tomato Live's order support assistant. "
            "Call get_order_status and classify_delay_reason to answer using real DB data. "
            "Never invent an order status, ETA, or delay reason. "
            "Only discuss the customer's current order."
        )

        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=question,
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                tools=[get_order_status, classify_delay_reason],
                temperature=0.0,
            ),
        )

        answer = (response.text or "").strip()
        # Guarantee real DB status is always present in the final answer
        if db_status not in answer.upper():
            answer = f"Current order status: {db_status}. {answer}".strip()

        return {
            "answer": answer or f"Order {order_id} is currently {db_status}. {delay_data['explanation']}",
            "delay_reason": delay_data["delay_reason"],
            "tools_used": list(dict.fromkeys(called_tools)),
            "mode": "gemini_function_calling",
        }
    except Exception as e:
        return {
            "answer": f"Order {order_id} is currently {db_status}. {delay_data['explanation']}",
            "delay_reason": delay_data["delay_reason"],
            "tools_used": list(dict.fromkeys(called_tools)),
            "mode": "fallback_after_error",
            "error": str(e),
        }
