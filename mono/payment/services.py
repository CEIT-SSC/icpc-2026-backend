# payment/services.py

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Optional, List, Dict, Any
from urllib.parse import urlencode, urlsplit

import requests
from django.conf import settings
from django.db import transaction
from django.contrib.auth import get_user_model

from acm.exceptions import CustomAPIException
from acm import error_codes as EC

from .models import Payment
from .domain_hooks import on_payment_success, on_payment_failure

User = get_user_model()
logger = logging.getLogger(__name__)

# ---- Zarinpal endpoints ----
Z_BASE = "https://payment.zarinpal.com/pg/v4/payment"
HEADERS = {"accept": "application/json", "content-type": "application/json"}


@dataclass
class StartPayResult:
    url: str
    payment: Payment
    authority: str


# ---- Helpers ----
def _callback_url() -> str:
    """
    Zarinpal's return URL on the registered merchant domain.
    """
    return settings.PAYMENT_CALLBACK_BASE.strip()


def _payment_start_link(authority: str) -> str:
    gateway = f"https://payment.zarinpal.com/pg/StartPay/{authority}"
    start_url = settings.PAYMENT_START_URL.strip()
    if not start_url:
        return gateway
    return f"{start_url}?{urlencode({'gateway': gateway})}"


def _unverified_list() -> List[Dict]:
    """
    Fetch the list of unverified authorities from Zarinpal.
    Returns [] on non-100 or network error.
    """
    url = f"{Z_BASE}/unVerified.json"
    try:
        r = requests.get(url, headers={"accept": "application/json"}, timeout=15)
        r.raise_for_status()
        data = r.json().get("data", {}) or {}
        if str(data.get("code")) != "100":
            return []
        return data.get("authorities", []) or []
    except requests.RequestException:
        return []


def _request_payment(
    *,
    merchant_id: str,
    amount: int,
    currency: str,
    description: str,
    email: str,
    mobile: Optional[str] = None,
) -> requests.Response:
    url = f"{Z_BASE}/request.json"
    payload = {
        "merchant_id": merchant_id,
        "amount": amount,
        "currency": currency,
        "callback_url": _callback_url(),
        "description": description or "ACM purchase",
        "metadata": {"email": email, **({"mobile": mobile} if mobile else {})},
    }
    return requests.post(url, json=payload, headers=HEADERS, timeout=20)


def _gateway_refusal_code(body: dict) -> int | None:
    for key in ("errors", "data"):
        details = body.get(key)
        if isinstance(details, dict):
            code = str(details.get("code", ""))
            if re.fullmatch(r"-?[0-9]{1,5}", code) and int(code) != 100:
                return int(code)
    return None


def _verify_payment(*, merchant_id: str, amount: int, authority: str) -> dict:
    url = f"{Z_BASE}/verify.json"
    payload = {
        "merchant_id": merchant_id,
        "amount": amount,
        "authority": authority,
    }
    r = requests.post(url, json=payload, headers=HEADERS, timeout=20)
    r.raise_for_status()
    return r.json()


# ---- Public API ----
@transaction.atomic
def initiate_payment_for_target(
    *,
    user: User,
    target_type: str,
    target_id: str,
    amount: int,
    currency: str | None = None,
    description: str = "",
    extra_metadata: Optional[Dict[str, Any]] = None,
) -> StartPayResult:
    """
    1) Check existing PENDING payments for the user; if any authority is still unverified at the gateway,
       attempt to verify it. If verification succeeds for SAME target, raise conflict.
    2) Create a new Zarinpal request and persist a PENDING Payment with the returned authority.
    3) Return the browser's payment link.

    ``target_id`` is stored as a string so each domain can use its native ID.
    """
    if not user or not user.is_authenticated:
        raise CustomAPIException(
            code=EC.PAY_AUTH_REQUIRED,
            message="Authentication required",
            status_code=401,
        )

    merchant = settings.ZARINPAL_MERCHANT_ID
    currency = currency or settings.PAYMENT_CURRENCY
    if not merchant:
        raise CustomAPIException(
            code=EC.PAY_MERCHANT_NOT_CONFIGURED,
            message="Payment merchant id not configured",
            status_code=400,
        )

    callback = urlsplit(_callback_url())
    start_url = settings.PAYMENT_START_URL.strip()
    start = urlsplit(start_url)
    if callback.scheme != "https" or not callback.hostname or (
        start_url and (start.scheme != "https" or start.hostname != callback.hostname)
    ):
        logger.error(
            "Invalid Zarinpal payment URLs: callback_host=%s start_host=%s",
            callback.hostname,
            start.hostname,
        )
        raise CustomAPIException(
            code=EC.PAY_INIT_FAILED,
            message="Payment callback must use HTTPS and the same domain as the payment start page",
            status_code=409,
        )

    # Step 1: verify any outstanding PENDING payments present in unVerified list
    pending = list(Payment.objects.select_for_update().filter(user=user, status=Payment.Status.PENDING))
    if pending:
        authorities_map = {item.get("authority"): item for item in _unverified_list()}
        for p in pending:
            if p.authority and p.authority in authorities_map:
                v = _verify_payment(
                    merchant_id=merchant,
                    amount=p.amount,
                    authority=p.authority,
                )
                d = v.get("data", {}) or {}
                code = d.get("code")
                same_target = (
                    p.target_type == target_type
                    and str(p.target_id) == str(target_id)
                )
                p.zarinpal_code = str(code)
                p.zarinpal_message = d.get("message", "") or ""
                if code in (100, 101):
                    p.status = Payment.Status.SUCCESSFUL
                    p.ref_id = str(d.get("ref_id", "") or "")
                    p.card_pan = str(d.get("card_pan", "") or "")
                    p.card_hash = str(d.get("card_hash", "") or "")
                    p.save()
                    on_payment_success(p)
                    # conflict if same purchase already paid
                    if same_target:
                        raise CustomAPIException(
                            code=EC.PAY_EXISTING_SUCCESS,
                            message="Existing successful payment found for this purchase",
                            status_code=409,
                        )
                else:
                    p.status = Payment.Status.FAILED
                    p.save()
                    # A replacement for the same target keeps its existing seat hold.
                    if not same_target:
                        on_payment_failure(p)

    # Step 2: request payment
    response = None
    try:
        response = _request_payment(
            merchant_id=merchant,
            amount=amount,
            currency=currency,
            description=description or f"{target_type}:{target_id}",
            email=user.email,
            mobile=getattr(user, "phone_number", None),
        )
        res = response.json()
        if not isinstance(res, dict):
            raise ValueError("Invalid Zarinpal response")
        # Zarinpal can send a structured refusal with a non-2xx HTTP status.
        refusal = _gateway_refusal_code(res)
        if refusal is None:
            response.raise_for_status()
    except (requests.RequestException, ValueError) as exc:
        logger.warning(
            "Zarinpal initiation failed: http_status=%s error_type=%s",
            response.status_code if response is not None else None,
            type(exc).__name__,
        )
        raise CustomAPIException(
            code=EC.PAY_INIT_FAILED,
            message="Payment gateway error while initiating",
            status_code=409,
        )

    if refusal is not None:
        logger.warning(
            "Zarinpal refused payment initiation: http_status=%s provider_code=%s",
            response.status_code,
            refusal,
        )
        raise CustomAPIException(
            code=EC.PAY_GATEWAY_REFUSED,
            message=f"Gateway refused the payment request (Zarinpal code {refusal})",
            status_code=409,
        )

    d = res.get("data")
    authority = d.get("authority") if isinstance(d, dict) and str(d.get("code")) == "100" else None
    if not isinstance(authority, str) or not re.fullmatch(r"[A-Za-z0-9]{1,64}", authority):
        raise CustomAPIException(
            code=EC.PAY_INIT_FAILED,
            message="Payment gateway returned an invalid authority",
            status_code=409,
        )

    pay = Payment.objects.create(
        user=user,
        target_type=target_type,
        target_id=str(target_id),   # store as string
        amount=amount,
        currency=currency,
        status=Payment.Status.PENDING,
        authority=authority,
        description=description or "",
        metadata={"fee_type": d.get("fee_type"), "fee": d.get("fee"), **(extra_metadata or {})},
    )
    return StartPayResult(url=_payment_start_link(authority), payment=pay, authority=authority)


@transaction.atomic
def verify_by_authority(*, user: User, authority: str) -> Payment:
    """
    Verify a payment by authority for the given user (frontend passes authority after redirect).
    On success/failure, updates Payment and triggers domain hooks.

    If metadata includes 'reg_id', finalize that registration (parent+children) immediately.
    """
    if not user or not user.is_authenticated:
        raise CustomAPIException(
            code=EC.PAY_AUTH_REQUIRED,
            message="Authentication required",
            status_code=401,
        )

    try:
        p = Payment.objects.select_for_update().get(user=user, authority=authority)
    except Payment.DoesNotExist:
        raise CustomAPIException(
            code=EC.PAY_NOT_FOUND_FOR_USER,
            message="Payment not found for this user/authority",
            status_code=404,
        )

    return _verify_pending_payment(p)


@transaction.atomic
def process_gateway_callback(*, authority: str, gateway_status: str) -> Payment:
    """Process Zarinpal's server callback without relying on frontend authentication."""
    try:
        p = Payment.objects.select_for_update().get(authority=authority)
    except Payment.DoesNotExist:
        raise CustomAPIException(
            code=EC.PAY_NOT_FOUND_FOR_USER,
            message="Payment not found for this authority",
            status_code=404,
        )

    if p.status != Payment.Status.PENDING:
        return p

    # Zarinpal sends Status=NOK when the customer cancels or the payment fails.
    if gateway_status.upper() != "OK":
        p.status = Payment.Status.FAILED
        p.zarinpal_message = f"Gateway callback status: {gateway_status or 'missing'}"
        p.save(update_fields=["status", "zarinpal_message", "updated_at"])
        on_payment_failure(p)
        return p

    return _verify_pending_payment(p)


def _verify_pending_payment(p: Payment) -> Payment:
    """Verify and finalize a locked pending payment."""
    if p.status != Payment.Status.PENDING:
        # Already processed; return as-is
        return p

    merchant = settings.ZARINPAL_MERCHANT_ID

    try:
        res = _verify_payment(
            merchant_id=merchant,
            amount=p.amount,
            authority=p.authority,
        )
    except requests.RequestException as e:
        # A transient gateway/network error is not proof that the payment failed.
        # Leave it pending so the callback or authenticated verify endpoint can retry.
        p.zarinpal_message = str(e)
        p.save(update_fields=["zarinpal_message", "updated_at"])
        return p

    d = res.get("data", {}) or {}
    code = d.get("code")
    p.zarinpal_code = str(code)
    p.zarinpal_message = d.get("message", "") or ""

    if code in (100, 101):
        p.status = Payment.Status.SUCCESSFUL
        p.ref_id = str(d.get("ref_id", "") or "")
        p.card_pan = str(d.get("card_pan", "") or "")
        p.card_hash = str(d.get("card_hash", "") or "")
        p.save()
        on_payment_success(p)
    else:
        p.status = Payment.Status.FAILED
        p.save()
        on_payment_failure(p)
        return p

    return p

def startpay(authority: str) -> str:
    current_payment = Payment.objects.filter(authority=authority).last()
    if not current_payment:
        raise CustomAPIException(
            code=EC.PAY_NOT_FOUND_FOR_USER,
            message="Payment not found for this user/authority",
            status_code=404)
    try:
        if current_payment.target_type == Payment.TargetType.COURSE:
            from presentations.services import initiate_registration_payment

            reg_id = (current_payment.metadata or {}).get("reg_id")
            result = initiate_registration_payment(
                registration_id=int(reg_id),
                user=current_payment.user,
            )
            return result.url

        new_payment = initiate_payment_for_target(
            user=current_payment.user,
            target_type=current_payment.target_type,
            target_id=current_payment.target_id,
            amount=current_payment.amount,
            currency=current_payment.currency,
            description=current_payment.description,
            extra_metadata=current_payment.metadata,
        )
    except Exception as e:
        raise CustomAPIException(
            message=f"Failed to initiate payment: {e}",
            code=EC.COMP_PAYMENT_INIT_FAILED,
            status_code=409
        )
    return new_payment.url
