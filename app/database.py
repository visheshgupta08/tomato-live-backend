import os
import sqlite3
import threading
from contextlib import contextmanager

DB_PATH = os.getenv("SQLITE_PATH", "tomato_live.db")
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

USE_POSTGRES = DATABASE_URL.startswith("postgresql://")
print("DB:", "postgres" if USE_POSTGRES else "sqlite")

MAX_PG_CONNS = 20
pg_pool = None
pg_semaphore = None
if USE_POSTGRES:
    import psycopg2
    from psycopg2.extras import RealDictCursor
    from psycopg2.pool import ThreadedConnectionPool

    pg_pool = ThreadedConnectionPool(minconn=1, maxconn=MAX_PG_CONNS, dsn=DATABASE_URL)
    pg_semaphore = threading.BoundedSemaphore(MAX_PG_CONNS)

db_lock = threading.RLock()


class CompatCursor:
    def __init__(self, cursor):
        self._cursor = cursor

    @property
    def rowcount(self):
        return self._cursor.rowcount

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    def __iter__(self):
        return iter(self._cursor)


class CompatConnection:
    def __init__(self, raw_conn, is_postgres: bool):
        self._conn = raw_conn
        self._is_postgres = is_postgres

    def execute(self, query: str, params=()):
        if self._is_postgres:
            pg_query = query.replace("?", "%s")
            cur = self._conn.cursor(cursor_factory=RealDictCursor)
            cur.execute(pg_query, params)
            return CompatCursor(cur)
        return self._conn.execute(query, params)

    def executescript(self, script: str):
        if self._is_postgres:
            cur = self._conn.cursor()
            cur.execute(script)
            return cur
        return self._conn.executescript(script)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


@contextmanager
def get_db():
    if USE_POSTGRES:
        pg_semaphore.acquire()
        raw_conn = None
        broken = False
        try:
            raw_conn = pg_pool.getconn()
            try:
                with raw_conn.cursor() as c:
                    c.execute("SELECT 1")
                raw_conn.rollback()
            except psycopg2.Error:
                pg_pool.putconn(raw_conn, close=True)
                raw_conn = pg_pool.getconn()
            conn = CompatConnection(raw_conn, is_postgres=True)
            yield conn
            conn.commit()
        except psycopg2.OperationalError:
            broken = True
            if raw_conn:
                try:
                    raw_conn.rollback()
                except Exception:
                    pass
            raise
        except Exception:
            if raw_conn:
                try:
                    raw_conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            if raw_conn:
                pg_pool.putconn(raw_conn, close=broken)
            pg_semaphore.release()
    else:
        with db_lock:
            raw_conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
            raw_conn.row_factory = sqlite3.Row
            raw_conn.execute("PRAGMA journal_mode=WAL;")
            raw_conn.execute("PRAGMA busy_timeout=30000;")
            raw_conn.execute("PRAGMA foreign_keys=ON;")
            conn = CompatConnection(raw_conn, is_postgres=False)
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()


def init_db():
    real_type = "DOUBLE PRECISION" if USE_POSTGRES else "REAL"
    with get_db() as conn:
        conn.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                role TEXT NOT NULL,
                capacity INTEGER DEFAULT 0,
                active_orders INTEGER DEFAULT 0,
                lat {real_type},
                lng {real_type},
                last_seen {real_type},
                created_at {real_type},
                CHECK (active_orders >= 0 AND active_orders <= capacity)
            );

            CREATE TABLE IF NOT EXISTS orders (
                id TEXT PRIMARY KEY,
                idempotency_key TEXT,
                customer_id TEXT NOT NULL,
                restaurant_id TEXT NOT NULL,
                rider_id TEXT,
                status TEXT NOT NULL,
                total {real_type} NOT NULL,
                pickup_lat {real_type} NOT NULL,
                pickup_lng {real_type} NOT NULL,
                drop_lat {real_type} NOT NULL,
                drop_lng {real_type} NOT NULL,
                payment_status TEXT DEFAULT 'PENDING',
                created_at {real_type} NOT NULL,
                updated_at {real_type} NOT NULL,
                UNIQUE(customer_id, idempotency_key)
            );

            CREATE TABLE IF NOT EXISTS offers (
                id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                rider_id TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at {real_type} NOT NULL,
                expires_at {real_type} NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS uq_offers_one_pending
            ON offers (order_id) WHERE status = 'PENDING';


            CREATE TABLE IF NOT EXISTS processed_webhooks (
                event_id TEXT PRIMARY KEY,
                processed_at {real_type} NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
            CREATE INDEX IF NOT EXISTS idx_offers_rider_status ON offers(rider_id, status);
            CREATE INDEX IF NOT EXISTS idx_offers_order_status ON offers(order_id, status);
            CREATE INDEX IF NOT EXISTS idx_users_role_last_seen ON users(role, last_seen);
            CREATE INDEX IF NOT EXISTS idx_users_role_lat_lng ON users (role, lat, lng);
            """
        )
