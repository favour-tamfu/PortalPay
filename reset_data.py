"""Clears all payments, passes and logins (keeps hotspots and prices).
Use it before recording the demo video.  Run:  python reset_data.py
"""
import db

db.init()
with db.tx() as c:
    for table in ("sessions", "passes", "customers", "orders"):
        c.execute(f"DELETE FROM {table}")
print("All payments, passes and logins cleared. Hotspots and prices kept.")
