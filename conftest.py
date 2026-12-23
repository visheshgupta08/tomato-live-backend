import os
import tempfile

_tmp_db = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp_db.close()

os.environ.pop("DATABASE_URL", None)
os.environ["SQLITE_PATH"] = _tmp_db.name
os.environ["ENABLE_EVAL_HOOKS"] = "true"
os.environ["PAYMENT_WEBHOOK_SECRET"] = "whsec_aiopen_r2_test"
os.environ["ADMIN_BOOTSTRAP_KEY"] = "test-admin-key"