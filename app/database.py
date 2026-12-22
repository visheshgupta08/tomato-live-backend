import sqlite3
import threading
from contextlib import contextmanager

DB_PATH = "tomato_live.db"

# Process-level write lock for extra safety under high concurrency
db_lock = threading.RLock()


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=30000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def get_db():
    with db_lock:
        conn = get_connection()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def init_db():
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                role TEXT NOT NULL,
                capacity INTEGER DEFAULT 0,
                active_orders INTEGER DEFAULT 0,
                lat REAL,
                lng REAL,
                last_seen REAL,
                created_at REAL
            );

            CREATE TABLE IF NOT EXISTS orders (
                id TEXT PRIMARY KEY,
                idempotency_key TEXT,
                customer_id TEXT NOT NULL,
                restaurant_id TEXT NOT NULL,
                rider_id TEXT,
                status TEXT NOT NULL,
                total REAL NOT NULL,
                pickup_lat REAL NOT NULL,
                pickup_lng REAL NOT NULL,
                drop_lat REAL NOT NULL,
                drop_lng REAL NOT NULL,
                payment_status TEXT DEFAULT 'PENDING',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE(customer_id, idempotency_key)
            );

            CREATE TABLE IF NOT EXISTS offers (
                id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                rider_id TEXT NOT NULL,
                status TEXT NOT NULL, -- PENDING, ACCEPTED, EXPIRED, REJECTED
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS processed_webhooks (
                event_id TEXT PRIMARY KEY,
                processed_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
            CREATE INDEX IF NOT EXISTS idx_offers_rider_status ON offers(rider_id, status);
            CREATE INDEX IF NOT EXISTS idx_offers_order_status ON offers(order_id, status);
            CREATE INDEX IF NOT EXISTS idx_users_role_last_seen ON users(role, last_seen);
            """
        )
