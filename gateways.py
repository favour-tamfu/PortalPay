"""Hotspot gateways: the part that actually opens internet access on a router.

SimulatedGateway is a stand-in router for demos without hardware: it records the
session and the simulator page shows the device as online.

MikroTikGateway adds a time-limited hotspot user through the RouterOS v7 REST API.
It is written against MikroTik's documented API but has not been tested on a real
router yet.
"""
import json
import os

import requests

import db


def _uptime(minutes: int) -> str:
    d, rem = divmod(minutes, 1440)
    h, m = divmod(rem, 60)
    return (f"{d}d" if d else "") + (f"{h}h" if h else "") + (f"{m}m" if m or not (d or h) else "")


class SimulatedGateway:
    name = "simulated"

    def grant(self, site_id: str, phone: str, code: str, minutes_left: int, device: str) -> dict:
        with db.tx() as c:
            c.execute("INSERT INTO sessions (phone, site_id, device, started_at) VALUES (?,?,?,?)",
                      (phone, site_id, device, db.now_iso()))
        return {"ok": True}


class MikroTikGateway:
    name = "mikrotik"

    def __init__(self):
        self.routers = json.loads(os.environ.get("MIKROTIK_ROUTERS", "{}") or "{}")

    def grant(self, site_id: str, phone: str, code: str, minutes_left: int, device: str) -> dict:
        r = self.routers.get(site_id)
        if not r:
            return {"ok": False, "error": f"No router configured for site {site_id}"}
        base = r["url"].rstrip("/") + "/rest/ip/hotspot/user"
        auth = (r["user"], r["password"])
        # The router's user profile should have shared-users=1, so a new login
        # disconnects the previous device on the router too.
        body = {"name": phone, "password": code, "limit-uptime": _uptime(minutes_left)}
        try:
            existing = requests.get(base, params={"name": phone}, auth=auth, timeout=5).json()
            if existing:
                requests.patch(f"{base}/{existing[0]['.id']}", json=body, auth=auth,
                               timeout=5).raise_for_status()
            else:
                requests.put(base, json=body, auth=auth, timeout=5).raise_for_status()
        except requests.RequestException as e:
            return {"ok": False, "error": str(e)}
        with db.tx() as c:
            c.execute("INSERT INTO sessions (phone, site_id, device, started_at) VALUES (?,?,?,?)",
                      (phone, site_id, device, db.now_iso()))
        # The portal then posts username/password to the router's link-login URL.
        return {"ok": True, "router_login": {"username": phone, "password": code}}


def get_gateway():
    return MikroTikGateway() if os.environ.get("GATEWAY", "simulated") == "mikrotik" else SimulatedGateway()
