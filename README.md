# PortalPay

Mobile Money payments for Wi-Fi hotspots, powered by MeSomb. A user joins a partner Wi-Fi, picks a pass, pays with MTN MoMo or Orange Money, and gets an access code that works at every partner hotspot.

MeSomb Developer Challenge 2026, track B.

## Run it on Windows

```
cd %USERPROFILE%\Documents\PortalPay
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
notepad .env
python app.py
```

Open http://localhost:5000. To use a phone on the same Wi-Fi, run `ipconfig`, find your IPv4 address and open `http://<that-address>:5000` on the phone (allow Python through Windows Firewall when asked).

`PAYMENT_MODE=fake` simulates payments. Test numbers: ending in `000` fails (balance), `111` times out, `222` confirms late. Set `PAYMENT_MODE=live` and the three MeSomb keys for real payments.

Run the tests with `python test_flow.py`.

## How it works

1. `POST /portal/<site>/pay` creates an order with our own id and starts a MeSomb collection in the background (`payments.LiveProvider`, official `pymesomb` SDK).
2. The order page polls `/api/order/<id>`. The customer approves on their phone.
3. On success the order moves from `pending` to `success` exactly once (conditional `UPDATE ... WHERE status='pending'`, `UNIQUE` pass per order), a pass is granted, and a 6-digit access code is issued. Only its hash is stored.
4. If the answer is lost, a reconciler asks MeSomb every 15 s (`check_transactions`, by our external id). `POST /mesomb/callback` triggers the same check; the callback body is never trusted.
5. The code logs a device in at any partner site (`gateways.py`). `SimulatedGateway` stands in for a router; `MikroTikGateway` adds a time-limited hotspot user over the RouterOS v7 REST API (not yet tested on hardware).
6. `/admin` shows revenue per hotspot, roaming logins, recent payments, and lets the operator change prices.

Secrets live only in `.env` and never reach the browser.
