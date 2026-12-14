"""SQLite storage for PortalPay. One file, no server to install."""
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

DB_PATH = os.environ.get("PORTALPAY_DB", os.path.join(os.path.dirname(__file__), "portalpay.db"))
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS sites (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    operator TEXT NOT NULL,
    city TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    minutes INTEGER NOT NULL,
    price INTEGER NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS customers (
    phone TEXT PRIMARY KEY,
    code_hash TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    phone TEXT NOT NULL,
    service TEXT NOT NULL,
    plan_id INTEGER NOT NULL,
    site_id TEXT NOT NULL,
    amount INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | success | failed
    mesomb_pk TEXT,
    message TEXT,
    reveal_code TEXT,                         -- shown once on the order page, then cleared
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS passes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    phone TEXT NOT NULL,
    order_id TEXT NOT NULL UNIQUE,            -- UNIQUE: one payment can never grant twice
    starts_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    phone TEXT NOT NULL,
    site_id TEXT NOT NULL,
    device TEXT,                              -- random id of the browser/device that logged in
    started_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
CREATE INDEX IF NOT EXISTS idx_passes_phone ON passes(phone);
"""

SEED_SITES = [
    ("cafe-mbeng", "Cafe Mbeng Wi-Fi", "Cafe Mbeng", "Bamenda"),
    ("hostel-molyko", "Molyko Student Hostel", "Molyko Residences", "Buea"),
]
SEED_PLANS = [
    ("1 hour", 60, 100),
    ("1 day", 24 * 60, 300),
    ("1 week", 7 * 24 * 60, 1500),
]


def now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def parse_iso(s):
    return datetime.fromisoformat(s)


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


@contextmanager
def tx():
    """A write transaction. Serialised with a lock so SQLite never sees two writers."""
    with _lock:
        conn = connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def query(sql, args=()):
    conn = connect()
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def query_one(sql, args=()):
    rows = query(sql, args)
    return rows[0] if rows else None


def init():
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(sessions)")]
        if "device" not in cols:  # databases created before this column existed
            conn.execute("ALTER TABLE sessions ADD COLUMN device TEXT")
        if not conn.execute("SELECT 1 FROM sites LIMIT 1").fetchone():
            conn.executemany("INSERT INTO sites VALUES (?,?,?,?)", SEED_SITES)
        if not conn.execute("SELECT 1 FROM plans LIMIT 1").fetchone():
            conn.executemany("INSERT INTO plans (name, minutes, price) VALUES (?,?,?)", SEED_PLANS)
    finally:
        conn.close()
