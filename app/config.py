import os
import secrets
from dotenv import load_dotenv

load_dotenv()

# Security & Auth (No hardcoded secret in public repo)
JWT_SECRET = os.getenv("JWT_SECRET") or secrets.token_urlsafe(32)
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_HOURS = 24

# Evaluation & Webhook
ENABLE_EVAL_HOOKS = os.getenv("ENABLE_EVAL_HOOKS", "false").lower() == "true"
PAYMENT_WEBHOOK_SECRET = os.getenv("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test")
WEBHOOK_TOLERANCE_SECONDS = 300  # 5 minutes replay protection

# Dispatch & Location Rules
RIDER_OFFLINE_SECONDS = 60
OFFER_TIMEOUT_SECONDS = 30
DISPATCH_RADIUS_KM = 10.0
DEFAULT_RIDER_CAPACITY = 2
