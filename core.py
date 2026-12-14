"""Business logic: orders, payments, passes, access codes. No web code here."""
import logging
import secrets
import threading
import time
import uuid
from datetime import timedelta

from werkzeug.security import check_password_hash, generate_password_hash

import db
from payments import FAILED, PENDING, SUCCESS, PaymentResult

log = logging.getLogger("portalpay")

RECONCILE_EVERY = 15          # seconds between checks of pending payments
RECONCILE_MIN_AGE = 20        # don't ask MeSomb about orders younger than this
PENDING_GIVE_UP = 30 * 60     # after 30 min with no answer, mark failed


class OrderError(Exception):
    pass


def create_order(phone, service, plan_id, site_id):
    plan = db.query_one("SELECT * FROM plans WHERE id=? AND active=1", (plan_id,))
    if not plan:
        raise OrderError("This pass is no longer available.")
    if not db.query_one("SELECT 1 FROM sites WHERE id=?", (site_id,)):
        raise OrderError("Unknown hotspot.")
    if service not in ("MTN", "ORANGE"):
        raise OrderError("Choose MTN MoMo or Orange Money.")
    # One payment at a time per number: stops double taps and request spam.
    busy = db.query_one("SELECT id FROM orders WHERE phone=? AND status='pending'", (phone,))
    if busy:
        return busy["id"]
    order_id = uuid.uuid4().hex
    now = db.now_iso()
    with db.tx() as c:
        c.execute(
            "INSERT INTO orders (id, phone, service, plan_id, site_id, amount, status, message,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (order_id, phone, service, plan["id"], site_id, plan["price"], PENDING,
             "Check your phone and approve the payment request.", now, now))
    return order_id


def start_payment(provider, order_id):
    """Run the MeSomb collect in a background thread so the page can poll."""
    def run():
        order = get_order(order_id)
        try:
            result = provider.collect(order)
        except Exception as e:  # never leave the customer stuck on a spinner
            log.exception("collect crashed")
            result = PaymentResult(PENDING, None, "Waiting for confirmation from the operator.")
        apply_result(order_id, result)
    threading.Thread(target=run, daemon=True).start()


def get_order(order_id):
    row = db.query_one(
        "SELECT o.*, p.name AS plan_name, p.minutes AS plan_minutes, s.name AS site_name"
        " FROM orders o JOIN plans p ON p.id=o.plan_id JOIN sites s ON s.id=o.site_id"
        " WHERE o.id=?", (order_id,))
    return dict(row) if row else None


def apply_result(order_id, result: PaymentResult):
    """Move an order out of 'pending' exactly once. Safe to call many times
    (from the collect thread, the reconciler and the MeSomb callback)."""
    if result.status == PENDING:
        with db.tx() as c:
            c.execute("UPDATE orders SET message=?, mesomb_pk=COALESCE(?, mesomb_pk), updated_at=?"
                      " WHERE id=? AND status='pending'",
                      (result.message, result.mesomb_pk, db.now_iso(), order_id))
        return False
    with db.tx() as c:
        cur = c.execute(
            "UPDATE orders SET status=?, mesomb_pk=COALESCE(?, mesomb_pk), message=?, updated_at=?"
            " WHERE id=? AND status='pending'",
            (result.status, result.mesomb_pk, result.message, db.now_iso(), order_id))
        if cur.rowcount == 0:
            return False                      # already final: ignore duplicates
        if result.status == SUCCESS:
            _grant_pass(c, order_id)
    log.info("order %s -> %s", order_id, result.status)
    return True


def _grant_pass(c, order_id):
    o = c.execute("SELECT o.*, p.minutes FROM orders o JOIN plans p ON p.id=o.plan_id"
                  " WHERE o.id=?", (order_id,)).fetchone()
    phone = o["phone"]
    now = db.parse_iso(db.now_iso())
    # Buying again while a pass is active extends it instead of wasting time.
    last = c.execute("SELECT MAX(expires_at) AS e FROM passes WHERE phone=?", (phone,)).fetchone()["e"]
    start = max(now, db.parse_iso(last)) if last else now
    expires = start + timedelta(minutes=o["minutes"])
    c.execute("INSERT OR IGNORE INTO passes (phone, order_id, starts_at, expires_at) VALUES (?,?,?,?)",
              (phone, order_id, start.isoformat(), expires.isoformat()))
    # New access code on every purchase; only its hash is kept long term.
    code = f"{secrets.randbelow(10**6):06d}"
    c.execute("INSERT INTO customers (phone, code_hash, created_at) VALUES (?,?,?)"
              " ON CONFLICT(phone) DO UPDATE SET code_hash=excluded.code_hash",
              (phone, generate_password_hash(code), db.now_iso()))
    c.execute("UPDATE orders SET reveal_code=? WHERE id=?", (code, order_id))


def take_reveal_code(order_id):
    """Return the access code once, then forget the plain text."""
    with db.tx() as c:
        row = c.execute("SELECT reveal_code FROM orders WHERE id=?", (order_id,)).fetchone()
        code = row["reveal_code"] if row else None
        if code:
            c.execute("UPDATE orders SET reveal_code=NULL WHERE id=?", (order_id,))
    return code


def minutes_left(phone):
    row = db.query_one("SELECT MAX(expires_at) AS e FROM passes WHERE phone=?", (phone,))
    if not row or not row["e"]:
        return 0
    left = (db.parse_iso(row["e"]) - db.parse_iso(db.now_iso())).total_seconds() / 60
    return max(0, int(left))


def current_device(phone):
    """Only the most recent login of an access code stays online (one device at a time)."""
    row = db.query_one("SELECT device FROM sessions WHERE phone=? ORDER BY id DESC LIMIT 1", (phone,))
    return row["device"] if row else None


def check_code(phone, code):
    row = db.query_one("SELECT code_hash FROM customers WHERE phone=?", (phone,))
    return bool(row and row["code_hash"] and check_password_hash(row["code_hash"], code or ""))


def reconcile_once(provider):
    """Ask MeSomb about payments still pending (missed callback, network drop...)."""
    rows = db.query("SELECT id, created_at FROM orders WHERE status='pending'")
    now = db.parse_iso(db.now_iso())
    for r in rows:
        age = (now - db.parse_iso(r["created_at"])).total_seconds()
        if age < RECONCILE_MIN_AGE:
            continue
        result = provider.check(r["id"])
        if result:
            apply_result(r["id"], result)
        elif age > PENDING_GIVE_UP:
            apply_result(r["id"], PaymentResult(
                FAILED, None, "We never got a confirmation for this payment. If you were charged,"
                " show this page to the hotspot staff."))


def start_reconciler(provider):
    def loop():
        while True:
            try:
                reconcile_once(provider)
            except Exception:
                log.exception("reconcile failed")
            time.sleep(RECONCILE_EVERY)
    threading.Thread(target=loop, daemon=True).start()


def dashboard_stats():
    today = db.now_iso()[:10]
    per_site = db.query(
        "SELECT s.id, s.name, s.operator, s.city,"
        " COALESCE(SUM(CASE WHEN o.status='success' THEN o.amount END),0) AS revenue,"
        " COALESCE(SUM(CASE WHEN o.status='success' AND substr(o.created_at,1,10)=? THEN o.amount END),0) AS today,"
        " COUNT(CASE WHEN o.status='success' THEN 1 END) AS sold,"
        " COUNT(CASE WHEN o.status='failed' THEN 1 END) AS failed"
        " FROM sites s LEFT JOIN orders o ON o.site_id=s.id GROUP BY s.id ORDER BY s.name", (today,))
    roaming = db.query(
        "SELECT s1.name AS paid_at, s2.name AS used_at, COUNT(DISTINCT se.id) AS n"
        " FROM sessions se JOIN passes pa ON pa.phone=se.phone"
        " JOIN orders o ON o.id=pa.order_id AND o.status='success'"
        " JOIN sites s1 ON s1.id=o.site_id JOIN sites s2 ON s2.id=se.site_id"
        " WHERE se.site_id<>o.site_id GROUP BY o.site_id, se.site_id")
    active = db.query_one("SELECT COUNT(DISTINCT phone) AS n FROM passes WHERE expires_at>?",
                          (db.now_iso(),))["n"]
    recent = db.query(
        "SELECT o.*, p.name AS plan_name, s.name AS site_name FROM orders o"
        " JOIN plans p ON p.id=o.plan_id JOIN sites s ON s.id=o.site_id"
        " ORDER BY o.created_at DESC LIMIT 30")
    return {"per_site": per_site, "roaming": roaming, "active": active, "recent": recent}
