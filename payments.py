"""Payment providers.

LiveProvider talks to MeSomb. FakeProvider simulates it so the whole flow can be
developed and demoed without spending money. Both return the same PaymentResult.
"""
import logging
import os
import random
import time
from dataclasses import dataclass
from typing import Optional

SUCCESS, FAILED, PENDING = "success", "failed", "pending"
log = logging.getLogger("portalpay.mesomb")


@dataclass
class PaymentResult:
    status: str                  # success | failed | pending
    mesomb_pk: Optional[str] = None
    message: str = ""


def detect_service(phone: str) -> Optional[str]:
    """Guess MTN or ORANGE from a 9-digit Cameroon number. The user can still override."""
    if len(phone) != 9 or not phone.startswith("6"):
        return None
    p2, p3 = phone[:2], phone[:3]
    if phone.startswith("6000000"):          # MeSomb sandbox test numbers
        return "MTN"
    if p2 == "67" or p3 in {"650", "651", "652", "653", "654", "680", "681", "682", "683"}:
        return "MTN"
    if p2 == "69" or p3 in {"655", "656", "657", "658", "659", "686", "687", "688", "689"}:
        return "ORANGE"
    return None


def normalize_phone(raw: str) -> Optional[str]:
    digits = "".join(c for c in (raw or "") if c.isdigit())
    if digits.startswith("237") and len(digits) == 12:
        digits = digits[3:]
    if len(digits) == 9 and digits.startswith("6"):
        return digits
    return None


# Plain-language messages for errors a customer can act on.
FRIENDLY = {
    "insufficient": "Not enough balance on this account. Top up and try again.",
    "timeout": "You didn't confirm in time. Try again and approve the request on your phone.",
    "cancel": "The payment was cancelled on the phone.",
    "invalid": "This number can't receive payment requests. Check the number and operator.",
    "default": "The payment didn't go through. Nothing was charged. Please try again.",
}


def friendly_message(raw: str) -> str:
    text = (raw or "").lower()
    if "insufficient" in text or "solde" in text or "balance" in text:
        return FRIENDLY["insufficient"]
    if "timeout" in text or "expired" in text or "expir" in text:
        return FRIENDLY["timeout"]
    if "cancel" in text or "annul" in text or "reject" in text:
        return FRIENDLY["cancel"]
    if "invalid" in text or "not found" in text or "incorrect" in text:
        return FRIENDLY["invalid"]
    return FRIENDLY["default"]


class FakeProvider:
    """Simulates MeSomb.

    Test numbers:
      ...000 -> fails (insufficient balance)
      ...111 -> customer doesn't confirm (timeout)
      ...222 -> stays pending, resolved later by the reconciler (success)
      anything else -> success after ~3 seconds
    """
    name = "fake"

    def __init__(self):
        self._late = {}

    def collect(self, order) -> PaymentResult:
        time.sleep(float(os.environ.get("FAKE_DELAY", "3")))
        phone = order["phone"]
        pk = f"FAKE-{random.randint(10**8, 10**9)}"
        if phone.endswith("000"):
            return PaymentResult(FAILED, pk, friendly_message("insufficient balance"))
        if phone.endswith("111"):
            return PaymentResult(FAILED, pk, friendly_message("timeout"))
        if phone.endswith("222"):
            self._late[order["id"]] = pk
            return PaymentResult(PENDING, None, "Waiting for confirmation from the operator.")
        return PaymentResult(SUCCESS, pk, "Payment confirmed.")

    def check(self, order_id) -> Optional[PaymentResult]:
        pk = self._late.pop(order_id, None)
        if pk:
            return PaymentResult(SUCCESS, pk, "Payment confirmed (late).")
        return None


class LiveProvider:
    """Real MeSomb collections through the official Python SDK (pymesomb)."""
    name = "live"

    def __init__(self):
        from pymesomb.operations import PaymentOperation
        app_key = os.environ.get("MESOMB_APP_KEY", "")
        access = os.environ.get("MESOMB_ACCESS_KEY", "")
        secret = os.environ.get("MESOMB_SECRET_KEY", "")
        if not (app_key and access and secret):
            raise RuntimeError("PAYMENT_MODE=live but MeSomb keys are missing in .env")
        self.op = PaymentOperation(app_key, access, secret)

    def collect(self, order) -> PaymentResult:
        from pymesomb.exceptions import (InvalidClientRequestException,
                                         PermissionDeniedException, ServerException,
                                         ServiceNotFoundException)
        try:
            resp = self.op.make_collect(
                amount=order["amount"],
                service=order["service"],
                payer=order["phone"],
                trx_id=order["id"],          # our own id, so we can look it up later
                mode="synchronous",
            )
        except (InvalidClientRequestException, ServiceNotFoundException) as e:
            log.warning("MeSomb rejected order %s: %s %s (code=%s)", order["id"],
                        type(e).__name__, e, getattr(e, "code", None))
            return PaymentResult(FAILED, None, friendly_message(str(e)))
        except PermissionDeniedException as e:
            # Our keys are wrong or the app is disabled. Not the customer's fault.
            log.error("MeSomb permission denied for order %s: %s (code=%s)", order["id"], e,
                      getattr(e, "code", None))
            return PaymentResult(FAILED, None, "Payments are temporarily unavailable at this hotspot.")
        except ServerException as e:
            # Unknown outcome: keep it pending, the reconciler will ask MeSomb later.
            log.warning("MeSomb server error for order %s: %s", order["id"], e)
            return PaymentResult(PENDING, None, "Waiting for confirmation from the operator.")
        except Exception as e:
            log.exception("Unexpected error calling MeSomb for order %s", order["id"])
            return PaymentResult(PENDING, None, "Waiting for confirmation from the operator.")

        trx = resp.transaction
        log.info("MeSomb answer for order %s: success=%s status=%s trx_status=%s message=%s",
                 order["id"], resp.success, resp.status, getattr(trx, "status", None), resp.message)
        if resp.is_operation_success() and resp.is_transaction_success():
            return PaymentResult(SUCCESS, trx.pk, "Payment confirmed.")
        status = (getattr(trx, "status", "") or resp.status or "").upper()
        if status == "PENDING":
            return PaymentResult(PENDING, trx.pk, "Waiting for confirmation from the operator.")
        return PaymentResult(FAILED, getattr(trx, "pk", None), friendly_message(resp.message or ""))

    def check(self, order_id) -> Optional[PaymentResult]:
        """Ask MeSomb for the true status of a transaction by our own id."""
        try:
            txs = self.op.check_transactions([order_id], source="EXTERNAL")
        except Exception:
            return None
        if not txs:
            return None
        t = txs[0]
        st = (t.status or "").upper()
        if st == "SUCCESS":
            return PaymentResult(SUCCESS, t.pk, "Payment confirmed.")
        if st in {"FAILED", "FAIL", "CANCELED", "CANCELLED", "REFUNDED"}:
            return PaymentResult(FAILED, t.pk, friendly_message(t.message or ""))
        return None


def get_provider():
    mode = os.environ.get("PAYMENT_MODE", "fake").lower()
    return LiveProvider() if mode == "live" else FakeProvider()
