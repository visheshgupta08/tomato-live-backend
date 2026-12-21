import os
from dotenv import load_dotenv

load_dotenv()

# Security & Auth
JWT_SECRET = os.getenv("JWT_SECRET", "tomato_live_dev_secret_change_in_prod")
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_HOURS = 24

# Evaluation & Webhook (Exact values required by Round 2 brief)
ENABLE_EVAL_HOOKS = os.getenv("ENABLE_EVAL_HOOKS", "true").lower() == "true"
PAYMENT_WEBHOOK_SECRET = os.getenv("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test")
WEBHOOK_TOLERANCE_SECONDS = 300  # 5 minutes replay protection

# Dispatch & Location Rules
RIDER_OFFLINE_SECONDS = 60
OFFER_TIMEOUT_SECONDS = 30
DISPATCH_RADIUS_KM = 10.0
DEFAULT_RIDER_CAPACITY = 2
