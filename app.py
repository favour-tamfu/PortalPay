"""PortalPay: Mobile Money payments for Wi-Fi hotspots, powered by MeSomb.

Run:  python app.py      then open http://localhost:5000
"""
import hmac
import logging
import os
import secrets
import threading

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

from flask import (Flask, abort, jsonify, redirect, render_template, request, session,  # noqa: E402
                   url_for)

import core  # noqa: E402
import db  # noqa: E402
from i18n import TEXT  # noqa: E402
from payments import detect_service, get_provider, normalize_phone  # noqa: E402
from gateways import get_gateway  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET") or os.urandom(32)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")

db.init()
provider = get_provider()
gateway = get_gateway()
core.start_reconciler(provider)


# ---------- helpers ----------

def lang():
    l = request.args.get("lang") or session.get("lang") or "en"
    return l if l in TEXT else "en"


@app.before_request
def remember_lang():
    if request.args.get("lang") in TEXT:
        session["lang"] = request.args["lang"]


@app.context_processor
def inject():
    return {"t": TEXT[lang()], "lang": lang(), "payment_mode": provider.name,
            "show_test_numbers": os.environ.get("SHOW_TEST_NUMBERS") == "1",
            "fmt_minutes": fmt_minutes}


@app.template_filter("local_time")
def local_time(iso):
    """UTC timestamp -> Cameroon time (UTC+1), e.g. '14 Dec 17:24'."""
    from datetime import timedelta
    return (db.parse_iso(iso) + timedelta(hours=1)).strftime("%d %b %H:%M")


def fmt_minutes(m):
    m = int(m)
    if m >= 1440:
        d, h = divmod(m, 1440)
        return f"{d}d {h // 60}h" if h >= 60 else f"{d}d"
    if m >= 60:
        return f"{m // 60}h {m % 60:02d}min"
    return f"{m} min"


def site_or_404(site_id):
    site = db.query_one("SELECT * FROM sites WHERE id=?", (site_id,))
    if not site:
        abort(404)
    return site


# ---------- hotspot simulator (stands in for the router's splash page) ----------

@app.get("/")
def home():
    sites = db.query("SELECT * FROM sites ORDER BY name")
    return render_template("home.html", sites=sites)


@app.get("/hotspot/<site_id>")
def hotspot(site_id):
    """What a phone sees right after joining the Wi-Fi. A real MikroTik router
    redirects to /portal/<site_id> by itself."""
    site = site_or_404(site_id)
    phone = session.get("phone")
    device = session.get("device")
    logged_in_here = bool(phone and device and session.get("online_at") == site_id)
    replaced = logged_in_here and core.current_device(phone) != device
    online = logged_in_here and not replaced and core.minutes_left(phone) > 0
    if replaced:
        session.pop("online_at", None)
    return render_template("hotspot.html", site=site, online=online, replaced=replaced,
                           left=core.minutes_left(phone) if phone else 0)


# ---------- captive portal ----------

@app.get("/portal/<site_id>")
def portal(site_id):
    site = site_or_404(site_id)
    plans = db.query("SELECT * FROM plans WHERE active=1 ORDER BY price")
    return render_template("portal.html", site=site, plans=plans,
                           error=request.args.get("error"), phone=session.get("phone", ""))


@app.post("/portal/<site_id>/pay")
def pay(site_id):
    site_or_404(site_id)
    t = TEXT[lang()]
    phone = normalize_phone(request.form.get("phone"))
    if not phone:
        return redirect(url_for("portal", site_id=site_id, error=t["err_phone"]))
    service = request.form.get("service") or detect_service(phone)
    if service not in ("MTN", "ORANGE"):
        return redirect(url_for("portal", site_id=site_id, error=t["err_operator"]))
    try:
        order_id = core.create_order(phone, service, int(request.form.get("plan_id", 0)), site_id)
    except (core.OrderError, ValueError) as e:
        return redirect(url_for("portal", site_id=site_id, error=str(e)))
    order = core.get_order(order_id)
    if order["status"] == "pending" and order["created_at"] == order["updated_at"]:
        core.start_payment(provider, order_id)
    session["phone"] = phone
    session.setdefault("orders", [])
    session["orders"] = (session["orders"] + [order_id])[-10:]
    return redirect(url_for("order_page", order_id=order_id))


def _owns(order_id):
    return order_id in session.get("orders", [])


@app.get("/order/<order_id>")
def order_page(order_id):
    order = core.get_order(order_id)
    if not order or not _owns(order_id):
        abort(404)
    return render_template("order.html", order=order)


@app.get("/api/order/<order_id>")
def order_status(order_id):
    order = core.get_order(order_id)
    if not order or not _owns(order_id):
        abort(404)
    data = {"status": order["status"], "message": order["message"]}
    if order["status"] == "success":
        codes = session.get("codes", {})
        if order_id not in codes:
            code = core.take_reveal_code(order_id)
            if code:
                codes[order_id] = code
                session["codes"] = codes
        data["code"] = codes.get(order_id)
        data["minutes_left"] = core.minutes_left(order["phone"])
        data["connect_url"] = url_for("connect", site_id=order["site_id"])
    return jsonify(data)


@app.post("/portal/<site_id>/connect")
def connect(site_id):
    """Log a device in with phone + access code. Works at ANY partner site."""
    site_or_404(site_id)
    t = TEXT[lang()]
    phone = normalize_phone(request.form.get("phone"))
    code = (request.form.get("code") or "").strip()
    if not phone or not core.check_code(phone, code):
        return redirect(url_for("portal", site_id=site_id, error=t["err_code"]))
    left = core.minutes_left(phone)
    if left <= 0:
        return redirect(url_for("portal", site_id=site_id, error=t["err_expired"]))
    device = secrets.token_hex(8)
    result = gateway.grant(site_id, phone, code, left, device)
    if not result.get("ok"):
        return redirect(url_for("portal", site_id=site_id, error=t["err_gateway"]))
    session["phone"] = phone
    session["device"] = device
    session["online_at"] = site_id
    return redirect(url_for("hotspot", site_id=site_id))


@app.post("/hotspot/<site_id>/disconnect")
def disconnect(site_id):
    session.pop("online_at", None)
    return redirect(url_for("hotspot", site_id=site_id))


# ---------- MeSomb callback ----------

@app.post("/mesomb/callback")
def mesomb_callback():
    """MeSomb notifies us here. We never trust the body: we re-check every
    pending payment with MeSomb's API using our signed credentials."""
    payload = request.get_json(silent=True) or request.form.to_dict() or {}
    logging.info("MeSomb callback received: keys=%s", sorted(payload.keys()))
    threading.Thread(target=core.reconcile_once, args=(provider,), daemon=True).start()
    return jsonify({"received": True})


# ---------- operator dashboard ----------

@app.route("/admin", methods=["GET", "POST"])
def admin():
    if request.method == "POST":
        pw = os.environ.get("ADMIN_PASSWORD", "")
        if pw and hmac.compare_digest(request.form.get("password", ""), pw):
            session["admin"] = True
        return redirect(url_for("admin"))
    if not session.get("admin"):
        return render_template("admin_login.html")
    plans = db.query("SELECT * FROM plans ORDER BY price")
    return render_template("admin.html", s=core.dashboard_stats(), plans=plans)


@app.post("/admin/plans/<int:plan_id>")
def admin_plan(plan_id):
    if not session.get("admin"):
        abort(403)
    try:
        price = int(request.form["price"])
    except (KeyError, ValueError):
        abort(400)
    if not 50 <= price <= 100000:
        abort(400)
    active = 1 if request.form.get("active") else 0
    with db.tx() as c:
        c.execute("UPDATE plans SET price=?, active=? WHERE id=?", (price, active, plan_id))
    return redirect(url_for("admin"))


@app.post("/admin/logout")
def admin_logout():
    session.pop("admin", None)
    return redirect(url_for("admin"))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print(f"\n  PortalPay running in {provider.name.upper()} payment mode, {gateway.name} gateway")
    print(f"  Open http://localhost:{port}  (from your phone: http://<laptop-ip>:{port})\n")
    app.run(host="0.0.0.0", port=port, threaded=True)
