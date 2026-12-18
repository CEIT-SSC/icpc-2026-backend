# payment/services.py

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Optional, List, Dict, Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import requests
from django.conf import settings
from django.core import signing
from django.db import transaction
from django.contrib.auth import get_user_model
from django.utils import timezone

from acm.exceptions import CustomAPIException
from acm import error_codes as EC

from .models import Payment
from .domain_hooks import on_payment_success, on_payment_failure

User = get_user_model()
logger = logging.getLogger(__name__)

COMPETITION_PAYMENT_SALT = "competition-payment"
COMPETITION_PAYMENT_LIFETIME = timedelta(minutes=30)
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


def _url_with_params(url: str, **params) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.update(params)
    return parts._replace(query=urlencode(query)).geturl()


def frontend_return_url(**params) -> str:
    return _url_with_params(settings.PAYMENT_FRONTEND_RETURN, **params)


def competition_payment_link(team) -> str:
    """Sign the approved fee and team ID for the durable email link."""
    amount = int(
        team.competition.signup_fee_aut if team.is_aut else team.competition.signup_fee_base
    )
    token = signing.Signer(salt=COMPETITION_PAYMENT_SALT).sign(
        f"{team.pk}:{amount}:{settings.PAYMENT_CURRENCY}"
    )
    base = settings.PAYMENT_EMAIL_LINK_BASE_URL or "https://aut-icpc.ir/api/payment/startpay/"
    return _url_with_params(base, token=token)


def stored_competition_payment_link(team) -> str:
    """Upgrade links that were stored before competition payments became on demand."""
    if "token" in dict(parse_qsl(urlsplit(team.payment_link).query)):
        return team.payment_link
    return competition_payment_link(team)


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
    1) Reconcile existing course payments for the user. Competition payments
       are reconciled under the team lock by the competition start flow.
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

    # Course reconciliation excludes competition attempts, which require the
    # team lock before taking payment locks.
    pending = []
    if target_type == Payment.TargetType.COURSE:
        pending = list(Payment.objects.select_for_update().filter(
            user=user, status=Payment.Status.PENDING, target_type=Payment.TargetType.COURSE,
        ))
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


def _lock_payment(queryset) -> Payment:
    payment = queryset.get()
    if payment.target_type == Payment.TargetType.COMPETITION:
        from competitions.models import TeamRequest

        TeamRequest.objects.select_for_update().get(pk=payment.target_id)
    return queryset.select_for_update().get()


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
        p = _lock_payment(Payment.objects.filter(user=user, authority=authority))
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
        p = _lock_payment(Payment.objects.filter(authority=authority))
    except Payment.DoesNotExist:
        raise CustomAPIException(
            code=EC.PAY_NOT_FOUND_FOR_USER,
            message="Payment not found for this authority",
            status_code=404,
        )

    if p.target_type == Payment.TargetType.COMPETITION and gateway_status.upper() == "OK":
        return _verify_competition_payment(p)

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
    if p.target_type == Payment.TargetType.COMPETITION:
        return _verify_competition_payment(p)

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

def _verify_competition_payment(p: Payment, *, renewing: bool = False) -> Payment:
    """Reconcile a competition attempt, including a delayed successful callback."""
    if p.status == Payment.Status.SUCCESSFUL:
        return p
    try:
        res = _verify_payment(
            merchant_id=settings.ZARINPAL_MERCHANT_ID,
            amount=p.amount,
            authority=p.authority,
        )
    except requests.HTTPError as exc:
        if exc.response is None:
            return p
        try:
            res = exc.response.json()
        except ValueError:
            return p
    except (requests.RequestException, ValueError):
        return p

    if not isinstance(res, dict):
        return p
    data = res.get("data")
    data = data if isinstance(data, dict) else {}
    code = str(data.get("code", ""))
    if code in ("100", "101"):
        p.status = Payment.Status.SUCCESSFUL
        p.ref_id = str(data.get("ref_id") or "")
        p.card_pan = str(data.get("card_pan") or "")
        p.card_hash = str(data.get("card_hash") or "")
        p.zarinpal_code = code
        p.zarinpal_message = str(data.get("message") or "")[:200]
        p.save()
        on_payment_success(p)
        return p

    refusal = _gateway_refusal_code(res)
    # An unpaid, still-valid authority may be reused. Unknown errors are
    # inconclusive, so keep the attempt available for later verification.
    if refusal in (-21, -22, -51, -54, -55) and (
        not renewing or _competition_attempt_expired(p)
    ):
        was_pending = p.status == Payment.Status.PENDING
        p.status = Payment.Status.FAILED
        p.zarinpal_code = str(refusal)
        p.save(update_fields=["status", "zarinpal_code", "updated_at"])
        if was_pending and not renewing:
            on_payment_failure(p)
    return p


def _competition_attempt_expired(payment: Payment) -> bool:
    return payment.created_at + COMPETITION_PAYMENT_LIFETIME <= timezone.now()


@transaction.atomic
def _start_competition_payment(*, team_id: int, amount: int, currency: str) -> str:
    from competitions.models import TeamRequest
    from competitions.services import mark_payment_final, participant_has_active_membership

    team = TeamRequest.objects.select_for_update().filter(pk=team_id).first()
    if team is None:
        raise CustomAPIException(code=EC.PAY_NOT_FOUND_FOR_USER, message="Team not found", status_code=404)

    attempts = Payment.objects.select_for_update().filter(
        user_id=team.submitter_id,
        target_type=Payment.TargetType.COMPETITION,
        target_id=str(team.pk),
    )
    successful = attempts.filter(status=Payment.Status.SUCCESSFUL).first()
    if successful:
        mark_payment_final(team)
        return frontend_return_url(authority=successful.authority, status="successful")
    if team.status == TeamRequest.Status.FINAL:
        raise CustomAPIException(code=EC.PAY_EXISTING_SUCCESS, message="Team is already paid", status_code=409)
    if team.status not in (TeamRequest.Status.PENDING_PAYMENT, TeamRequest.Status.PAYMENT_REJECTED):
        raise CustomAPIException(code=EC.COMP_PAYMENT_INIT_FAILED, message="Team is not eligible for payment", status_code=409)
    if team.status == TeamRequest.Status.PAYMENT_REJECTED and any(
        participant_has_active_membership(team.competition, email)
        for email in team.members.values_list("email", flat=True)
    ):
        raise CustomAPIException(
            code=EC.COMP_PAYMENT_INIT_FAILED,
            message="A team member already belongs to another active team",
            status_code=409,
        )

    # Preserve the amount of an existing approved purchase, including old emails.
    original = attempts.order_by("pk").first()
    if original:
        amount, currency = original.amount, original.currency

    active = None
    unresolved = False
    for payment in attempts.filter(
        status__in=(Payment.Status.PENDING, Payment.Status.FAILED)
    ).exclude(authority="").order_by("-pk"):
        if (
            payment.status == Payment.Status.FAILED
            and _competition_attempt_expired(payment)
            and payment.updated_at >= payment.created_at + COMPETITION_PAYMENT_LIFETIME
            and payment.zarinpal_code in ("-21", "-22", "-51", "-54", "-55")
        ):
            continue
        # Older failed callbacks may have arrived before the actual payment.
        payment.status = Payment.Status.PENDING
        payment = _verify_competition_payment(payment, renewing=True)
        if payment.status == Payment.Status.SUCCESSFUL:
            return frontend_return_url(authority=payment.authority, status="successful")
        if payment.status == Payment.Status.PENDING:
            if _competition_attempt_expired(payment):
                unresolved = True
            elif active is None:
                active = payment

    if unresolved:
        raise CustomAPIException(
            code=EC.PAY_VERIFY_FAILED,
            message="Previous payment could not be verified. Please retry shortly.",
            status_code=409,
        )
    if active:
        active.save(update_fields=["status", "updated_at"])
        if team.status != TeamRequest.Status.PENDING_PAYMENT:
            team.status = TeamRequest.Status.PENDING_PAYMENT
            team.save(update_fields=["status"])
        return _payment_start_link(active.authority)

    result = initiate_payment_for_target(
        user=team.submitter,
        target_type=Payment.TargetType.COMPETITION,
        target_id=str(team.pk),
        amount=amount,
        currency=currency,
        description=f"Competition {team.competition.name} #{team.pk}",
    )
    team.status = TeamRequest.Status.PENDING_PAYMENT
    team.save(update_fields=["status"])
    return result.url


def startpay(authority: str | None = None, *, token: str | None = None) -> str:
    if token:
        try:
            team_id, amount, currency = signing.Signer(salt=COMPETITION_PAYMENT_SALT).unsign(token).split(":")
            team_id, amount = int(team_id), int(amount)
        except (signing.BadSignature, ValueError):
            raise CustomAPIException(code=EC.PAY_NOT_FOUND_FOR_USER, message="Invalid payment link", status_code=404)
        return _start_competition_payment(team_id=team_id, amount=amount, currency=currency)

    if not authority:
        raise CustomAPIException(code=EC.PAY_NOT_FOUND_FOR_USER, message="Invalid payment link", status_code=404)
    current_payment = Payment.objects.filter(authority=authority).last()
    if not current_payment:
        raise CustomAPIException(
            code=EC.PAY_NOT_FOUND_FOR_USER,
            message="Payment not found for this user/authority",
            status_code=404)
    if current_payment.target_type == Payment.TargetType.COMPETITION:
        return _start_competition_payment(
            team_id=int(current_payment.target_id),
            amount=current_payment.amount,
            currency=current_payment.currency,
        )
    try:
        if current_payment.target_type == Payment.TargetType.COURSE:
            from presentations.services import initiate_registration_payment

            reg_id = (current_payment.metadata or {}).get("reg_id")
            result = initiate_registration_payment(
                registration_id=int(reg_id),
                user=current_payment.user,
            )
            return result.url

    except Exception as e:
        raise CustomAPIException(
            message=f"Failed to initiate payment: {e}",
            code=EC.COMP_PAYMENT_INIT_FAILED,
            status_code=409
        )
    raise CustomAPIException(code=EC.PAY_NOT_FOUND_FOR_USER, message="Invalid payment target", status_code=404)
