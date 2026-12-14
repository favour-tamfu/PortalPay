"""End-to-end tests in fake payment mode.  Run:  python test_flow.py"""
import os
import tempfile
import time

os.environ["PORTALPAY_DB"] = os.path.join(tempfile.mkdtemp(), "test.db")
os.environ["PAYMENT_MODE"] = "fake"
os.environ["FAKE_DELAY"] = "0.2"
os.environ["ADMIN_PASSWORD"] = "secret"

import app as portal  # noqa: E402
import core  # noqa: E402
import db  # noqa: E402
from payments import SUCCESS, PaymentResult  # noqa: E402

core.RECONCILE_MIN_AGE = 0
A, B = "cafe-mbeng", "hostel-molyko"
passed = 0


def check(cond, label):
    global passed
    assert cond, "FAILED: " + label
    passed += 1
    print("  ok -", label)


def buy(client, phone, plan_id=1, site=A, service=None):
    data = {"phone": phone, "plan_id": plan_id}
    if service:
        data["service"] = service
    r = client.post(f"/portal/{site}/pay", data=data)
    assert r.status_code == 302, r.status_code
    loc = r.headers["Location"]
    if "/order/" not in loc:
        return None, loc
    oid = loc.rsplit("/", 1)[1]
    for _ in range(50):
        d = client.get(f"/api/order/{oid}").get_json()
        if d["status"] != "pending":
            return oid, d
        time.sleep(0.1)
    return oid, d


def main():
    c = portal.app.test_client()

    print("Successful payment and roaming")
    oid, d = buy(c, "677123456")
    check(d["status"] == "success", "payment succeeds")
    check(d.get("code") and len(d["code"]) == 6, "access code shown to the payer")
    code = d["code"]
    check(c.get(f"/api/order/{oid}").get_json()["code"] == code, "code still visible on refresh (same device)")
    check(db.query_one("SELECT reveal_code FROM orders WHERE id=?", (oid,))["reveal_code"] is None,
          "plain code erased from the database")
    check(55 <= d["minutes_left"] <= 60, "1-hour pass granted")
    r = c.post(f"/portal/{A}/connect", data={"phone": "677123456", "code": code})
    check("/hotspot/" + A in r.headers["Location"], "login at the hotspot where it was bought")
    ONLINE = 'background:var(--good)"></span>'
    check(ONLINE in c.get(f"/hotspot/{A}").get_data(as_text=True), "hotspot page shows online")
    other = portal.app.test_client()
    r = other.post(f"/portal/{B}/connect", data={"phone": "677 12 34 56", "code": code})
    check("/hotspot/" + B in r.headers["Location"], "same code works at a different partner hotspot")
    check(ONLINE in other.get(f"/hotspot/{B}").get_data(as_text=True), "new device is online")
    first = c.get(f"/hotspot/{A}").get_data(as_text=True)
    check("another device" in first and ONLINE not in first,
          "first device is disconnected and told why (one device per code)")

    print("Security")
    r = other.post(f"/portal/{B}/connect", data={"phone": "677123456", "code": "000000"})
    check("/portal/" in r.headers["Location"], "wrong code refused")
    check(other.get(f"/api/order/{oid}").status_code == 404, "another device can't read the order")
    check(other.get(f"/order/{oid}").status_code == 404, "another device can't open the order page")

    print("Failures")
    _, d = buy(c, "677123000")
    check(d["status"] == "failed" and "balance" in d["message"].lower(), "insufficient balance explained")
    _, d = buy(c, "699123111")
    check(d["status"] == "failed" and "confirm" in d["message"].lower(), "timeout explained")
    _, loc = buy(c, "12345")
    check("/portal/" in loc, "invalid number refused before any payment")
    _, loc = buy(c, "677123456", plan_id=999)
    check("/portal/" in loc, "unknown pass refused")

    print("Late confirmation and duplicate notifications")
    oid2, d = buy(c, "690000222")
    check(d["status"] == "pending", "payment stays pending when the operator is slow")
    core.reconcile_once(portal.provider)
    check(core.get_order(oid2)["status"] == SUCCESS, "reconciler picks up the late success")
    before = db.query_one("SELECT COUNT(*) n FROM passes")["n"]
    core.apply_result(oid2, PaymentResult(SUCCESS, "X", "dup"))
    core.apply_result(oid2, PaymentResult("failed", "X", "late fail"))
    check(db.query_one("SELECT COUNT(*) n FROM passes")["n"] == before, "duplicate result doesn't grant twice")
    check(core.get_order(oid2)["status"] == SUCCESS, "final status can't be overwritten")
    r = c.post("/mesomb/callback", json={"anything": 1})
    check(r.status_code == 200, "callback endpoint answers")

    print("Buying again extends the pass")
    _, d = buy(c, "677123456", plan_id=1)
    check(115 <= d["minutes_left"] <= 120, "second hour added on top of the first")

    print("Operator dashboard")
    adm = portal.app.test_client()
    check("Sign in" in adm.get("/admin").get_data(as_text=True), "dashboard needs a password")
    adm.post("/admin", data={"password": "wrong"})
    check("Sign in" in adm.get("/admin").get_data(as_text=True), "wrong password refused")
    adm.post("/admin", data={"password": "secret"})
    html = adm.get("/admin").get_data(as_text=True)
    check("Revenue" in html and "Roaming" in html, "dashboard loads")
    check("Cafe Mbeng Wi-Fi" in html and "Molyko Student Hostel" in html and "No roaming logins yet" not in html,
          "roaming login is recorded")
    adm.post("/admin/plans/1", data={"price": "150", "active": "on"})
    check(db.query_one("SELECT price FROM plans WHERE id=1")["price"] == 150, "operator can change a price")

    print("Pages render (EN and FR)")
    for url in ["/", f"/hotspot/{A}", f"/portal/{A}", f"/portal/{A}?lang=fr"]:
        check(c.get(url).status_code == 200, f"GET {url}")
    check("Choisissez" in c.get(f"/portal/{A}?lang=fr").get_data(as_text=True), "French text")

    print(f"\nAll {passed} checks passed.")


if __name__ == "__main__":
    main()
