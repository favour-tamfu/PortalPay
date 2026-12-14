"""Checks the MeSomb connection and shows MeSomb's exact answer. Never prints your keys.

Run:  python check_mesomb.py            (checks the keys only)
      python check_mesomb.py 677550203  (also tries a 100 FCFA collection)
"""
import json
import os
import sys
import uuid

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

from pymesomb.operations import PaymentOperation  # noqa: E402

app_key = os.environ.get("MESOMB_APP_KEY", "")
access = os.environ.get("MESOMB_ACCESS_KEY", "")
secret = os.environ.get("MESOMB_SECRET_KEY", "")
print(f"Keys found: application={len(app_key)} chars, access={len(access)} chars, secret={len(secret)} chars")

op = PaymentOperation(app_key, access, secret)


def show_error(e):
    print(f"  ERROR {type(e).__name__}: {e}")
    code = getattr(e, "code", None)
    if code:
        print(f"  code: {code}")


print("\n1) Application status")
try:
    a = op.get_status()
    print(f"  OK - application: {getattr(a, 'name', '?')}, countries: {getattr(a, 'countries', '?')}")
    print(f"  balances: {getattr(a, 'balances', '?')}")
except Exception as e:
    show_error(e)

if len(sys.argv) > 1:
    phone = sys.argv[1]
    service = sys.argv[2] if len(sys.argv) > 2 else "MTN"
    print(f"\n2) Collect 100 XAF from {phone} via {service}")
    try:
        r = op.make_collect(amount=100, service=service, payer=phone, trx_id=uuid.uuid4().hex)
        data = r.get_data()
        print("  success:", data.get("success"), "| status:", data.get("status"), "| message:", data.get("message"))
        trx = data.get("transaction") or {}
        print("  transaction:", json.dumps({k: trx.get(k) for k in ("pk", "status", "amount", "service", "b_party", "message")}))
    except Exception as e:
        show_error(e)
