import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from acm import error_codes as EC
from presentations.models import Course, Registration
from .models import Payment
from .services import (
    _request_payment,
    _verify_payment,
    process_gateway_callback,
    startpay,
)


@override_settings(
    PAYMENT_FRONTEND_RETURN="https://frontend.example/payment/status/",
    ZARINPAL_MERCHANT_ID="merchant-id",
)
class CallbackTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            email="payer@example.com", password="password"
        )
        self.payment = Payment.objects.create(
            user=self.user,
            target_type=Payment.TargetType.COURSE,
            target_id="",
            amount=10000,
            authority="A000000000000000000000000000001",
        )

    @patch("payment.services.on_payment_success")
    @patch("payment.services._verify_payment")
    def test_callback_verifies_without_frontend_authentication(self, verify, success_hook):
        verify.return_value = {
            "data": {"code": 100, "ref_id": 123, "message": "Paid"}
        }

        response = self.client.get(
            "/api/payment/callback/",
            {"Authority": self.payment.authority, "Status": "OK"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url,
            "https://frontend.example/payment/status/"
            f"?authority={self.payment.authority}&status=successful",
        )
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.Status.SUCCESSFUL)
        success_hook.assert_called_once()

    @patch("payment.services.on_payment_failure")
    def test_cancelled_callback_marks_payment_failed(self, failure_hook):
        response = self.client.get(
            "/api/payment/callback/",
            {"Authority": self.payment.authority, "Status": "NOK"},
        )

        self.assertEqual(response.status_code, 302)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.Status.FAILED)
        failure_hook.assert_called_once()


@override_settings(
    PAYMENT_CALLBACK_BASE="https://backend.example/api/payment/callback/",
    PAYMENT_CURRENCY="IRT",
    ZARINPAL_MERCHANT_ID="merchant-id",
)
class IRTGatewayPayloadTests(TestCase):
    @patch("payment.services.requests.post")
    def test_request_sends_irt_and_verify_reuses_toman_amount(self, post):
        post.return_value.raise_for_status.return_value = None
        post.return_value.json.return_value = {"data": {"code": 100}}

        _request_payment(
            merchant_id="merchant-id",
            amount=85_000,
            currency="IRT",
            description="presentation",
            email="buyer@example.com",
        )
        request_payload = post.call_args.kwargs["json"]

        _verify_payment(
            merchant_id="merchant-id",
            amount=85_000,
            authority="authority",
        )
        verify_payload = post.call_args.kwargs["json"]

        self.assertEqual(request_payload["amount"], 85_000)
        self.assertEqual(request_payload["currency"], "IRT")
        self.assertEqual(verify_payload["amount"], 85_000)
        self.assertNotIn("currency", verify_payload)


@override_settings(
    ZARINPAL_MERCHANT_ID="merchant-id",
    PAYMENT_START_URL="https://ceit-ssc.ir/payment/start",
    PAYMENT_CALLBACK_BASE="https://ceit-ssc.ir/payment/acpc/zarinpal/callback",
)
class CoursePaymentLifecycleTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            email="course-payer@example.com",
            password="password",
            is_email_verified=True,
        )
        self.course = Course.objects.create(
            name="One-seat presentation",
            offering_type=Course.OfferingType.ONLINE_PRESENTATION,
            capacity=1,
        )
        self.registration = Registration.objects.create(
            course=self.course,
            user=self.user,
            price=self.course.price,
            status=Registration.Status.APPROVED,
        )
        self.payment = Payment.objects.create(
            user=self.user,
            target_type=Payment.TargetType.COURSE,
            target_id=str(self.registration.id),
            amount=self.registration.price,
            currency="IRT",
            authority="COURSE-AUTHORITY",
            metadata={
                "reg_id": self.registration.id,
                "course_id": self.course.id,
            },
        )

    @override_settings(PAYMENT_CALLBACK_BASE="https://aut-icpc.ir/api/payment/callback/")
    @patch("payment.services.requests.post")
    def test_payment_rejects_an_acpc_callback_with_the_ssc_handoff(self, post):
        client = APIClient()
        client.force_authenticate(self.user)
        with self.assertLogs("payment.services", level="ERROR"):
            response = client.post(
                f"/api/presentations/me/registrations/{self.registration.pk}/payment/"
            )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["errorCode"], EC.PAY_INIT_FAILED)
        self.assertIn("same domain", response.data["errorMessage"])
        post.assert_not_called()

    @patch("payment.services._unverified_list", return_value=[])
    @patch("payment.services.requests.post")
    def test_payment_reads_a_gateway_refusal_on_http_422(self, post, _unverified):
        gateway_response = requests.Response()
        gateway_response.status_code = 422
        gateway_response._content = json.dumps({
            "data": [],
            "errors": {"code": -9, "message": "Gateway validation details"},
        }).encode()
        post.return_value = gateway_response
        client = APIClient()
        client.force_authenticate(self.user)

        with self.assertLogs("payment.services", level="WARNING") as logs:
            response = client.post(
                f"/api/presentations/me/registrations/{self.registration.pk}/payment/"
            )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["errorCode"], EC.PAY_GATEWAY_REFUSED)
        self.assertIn("Zarinpal code -9", response.data["errorMessage"])
        self.assertIn("http_status=422 provider_code=-9", logs.output[0])
        self.assertNotIn("Gateway validation details", logs.output[0])
        self.assertEqual(Payment.objects.filter(user=self.user).count(), 1)

    @patch("payment.services._unverified_list", return_value=[])
    @patch("payment.services.requests.post")
    def test_payment_start_returns_ssc_handoff_to_client(self, post, _unverified):
        authority = "A000000000000000000000000000001"
        post.return_value.json.return_value = {
            "data": {"code": 100, "authority": authority}
        }
        client = APIClient()
        client.force_authenticate(self.user)

        response = client.post(
            f"/api/presentations/me/registrations/{self.registration.pk}/payment/"
        )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["authority"], authority)
        link = urlsplit(response.data["payment_link"])
        self.assertEqual(
            (link.scheme, link.netloc, link.path),
            ("https", "ceit-ssc.ir", "/payment/start"),
        )
        self.assertEqual(
            parse_qs(link.query),
            {"gateway": [f"https://payment.zarinpal.com/pg/StartPay/{authority}"]},
        )
        self.assertEqual(
            post.call_args.kwargs["json"]["callback_url"],
            "https://ceit-ssc.ir/payment/acpc/zarinpal/callback",
        )
        payment = Payment.objects.get(pk=response.data["payment_id"])
        self.assertEqual(payment.authority, authority)
        self.assertEqual(payment.status, Payment.Status.PENDING)
        self.registration.refresh_from_db()
        self.assertEqual(self.registration.payment_link, response.data["payment_link"])

    @patch("presentations.services.send_status_change_email")
    @patch("payment.services._verify_payment")
    def test_successful_payment_finalizes_reserved_seat(self, verify, _email):
        verify.return_value = {
            "data": {"code": 100, "ref_id": 123, "message": "Paid"}
        }

        process_gateway_callback(
            authority=self.payment.authority,
            gateway_status="OK",
        )

        self.registration.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.Status.SUCCESSFUL)
        self.assertEqual(self.registration.status, Registration.Status.FINAL)
        self.assertEqual(self.course.remained_capacity(), 0)

    def test_failed_payment_releases_approved_seat(self):
        process_gateway_callback(
            authority=self.payment.authority,
            gateway_status="NOK",
        )

        self.registration.refresh_from_db()
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.Status.FAILED)
        self.assertEqual(self.registration.status, Registration.Status.CANCELLED)
        self.assertEqual(self.course.remained_capacity(), 1)

    @patch("presentations.services.send_email_with_custom_template")
    def test_failed_payment_promotes_the_next_waitlisted_registration(
        self, promotion_email
    ):
        waiting_user = get_user_model().objects.create_user(
            email="next-payer@example.com",
            is_email_verified=True,
        )
        waiting = Registration.objects.create(
            course=self.course,
            user=waiting_user,
            price=self.course.price,
            status=Registration.Status.RESERVED,
        )
        with self.captureOnCommitCallbacks(execute=True):
            process_gateway_callback(
                authority=self.payment.authority,
                gateway_status="NOK",
            )

        self.registration.refresh_from_db()
        waiting.refresh_from_db()
        self.assertEqual(self.registration.status, Registration.Status.CANCELLED)
        self.assertEqual(waiting.status, Registration.Status.APPROVED)
        self.assertEqual(waiting.payment_link, "")
        self.assertEqual(self.course.remained_capacity(), 0)
        promotion_email.assert_called_once()

    @patch("presentations.services.send_status_change_email")
    @patch("presentations.services.initiate_payment_for_target")
    def test_retry_reclaims_capacity_before_issuing_link(self, initiate, _email):
        process_gateway_callback(
            authority=self.payment.authority,
            gateway_status="NOK",
        )
        initiate.return_value.url = "https://payment.example/retry"

        link = startpay(self.payment.authority)

        self.registration.refresh_from_db()
        self.assertEqual(link, "https://payment.example/retry")
        self.assertEqual(self.registration.status, Registration.Status.APPROVED)
        self.assertEqual(self.course.remained_capacity(), 0)
