from datetime import timedelta
from html import escape
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from notification.models import Notification
from notification.tasks import send_notification_task
from payment.models import Payment

from .models import Competition, CompetitionFieldConfig, TeamMember, TeamRequest
from .services import _hash_token, backoffice_approve_request, submit_team_request


class MemberApprovalEmailTests(TestCase):
    @override_settings(
        COMPETITION_APPROVAL_REDIRECT_URL="https://aut-icpc.ir/idk?lang=en",
    )
    @patch("notification.tasks.get_email_provider")
    @patch("notification.tasks.send_notification_task.delay")
    def test_sent_invitation_link_approves_the_invited_member(self, _delay, get_provider):
        submitter = get_user_model().objects.create_user(
            email="captain@example.com", is_email_verified=True
        )
        competition = Competition.objects.create(
            name="Programming contest", min_team_size=2, max_team_size=2
        )
        CompetitionFieldConfig.objects.create(competition=competition)
        guest_email = "member@example.com"
        request = submit_team_request(
            competition=competition,
            submitter=submitter,
            team_name="Team & Friends",
            participants=[
                {
                    "email": submitter.email,
                    "first_name": "Team",
                    "last_name": "Captain",
                    "phone_number": "09120000000",
                },
                {
                    "email": guest_email,
                    "first_name": "Ada",
                    "last_name": "Lovelace",
                    "phone_number": "09120000001",
                },
            ],
        )
        invitation = Notification.objects.get(
            to=guest_email, template__code="COMPETITION_MEMBER_APPROVAL"
        )
        send_notification_task.run(invitation.pk)

        message = get_provider.return_value.send.call_args.kwargs
        link = invitation.context["action_link"]
        self.assertEqual(invitation.context["approval_link"], link)
        self.assertIn("Hello Ada Lovelace,", message["html"])
        self.assertIn("Team &amp; Friends", message["html"])
        self.assertIn(f'href="{escape(link)}"', message["html"])
        self.assertIn(f"Approve: {link}", message["text"])
        self.assertIn("Team & Friends", message["text"])

        url = urlsplit(link)
        self.assertEqual((url.scheme, url.netloc, url.path), ("https", "aut-icpc.ir", "/idk"))
        query = parse_qs(url.query)
        self.assertEqual(query["lang"], ["en"])
        self.assertEqual(query["rid"], [str(request.pk)])

        response = self.client.post(
            "/api/competitions/member/approve/",
            {
                "request_id": int(query["rid"][0]),
                "token": query["token"][0],
                "accept": True,
            },
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual(
            request.members.get(email=guest_email).approval_status,
            TeamMember.ApprovalStatus.APPROVED,
        )
        request.refresh_from_db()
        self.assertEqual(request.status, TeamRequest.Status.PENDING_INVESTIGATION)


@override_settings(
    PAYMENT_EMAIL_LINK_BASE_URL="https://aut-icpc.ir/api/payment/startpay/",
    PAYMENT_START_URL="https://ceit-ssc.ir/payment/start",
    PAYMENT_CALLBACK_BASE="https://ceit-ssc.ir/payment/acpc/zarinpal/callback",
    PAYMENT_FRONTEND_RETURN="https://aut-icpc.ir/payment/status/",
    ZARINPAL_MERCHANT_ID="merchant-id",
    PAYMENT_CURRENCY="IRT",
)
class CompetitionPaymentTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            email="captain@example.com", is_email_verified=True
        )
        self.competition = Competition.objects.create(
            name="Programming contest", signup_fee_base=120_000
        )
        self.team = TeamRequest.objects.create(
            competition=self.competition,
            submitter=self.user,
            status=TeamRequest.Status.PENDING_INVESTIGATION,
        )
        TeamMember.objects.create(request=self.team, email=self.user.email)

    def _gateway_response(self, authority):
        response = Mock()
        response.json.return_value = {"data": {"code": 100, "authority": authority}}
        return response

    @patch("notification.tasks.send_notification_task.delay")
    @patch("payment.services._verify_payment")
    @patch("payment.services._request_payment")
    def test_email_link_renews_and_late_completion_finalizes_only_once(self, request_payment, verify, _send):
        request_payment.side_effect = [
            self._gateway_response("A123"),
            self._gateway_response("A456"),
        ]
        with self.captureOnCommitCallbacks(execute=True):
            backoffice_approve_request(self.team)
        self.team.refresh_from_db()
        email = Notification.objects.get(template__code="COMPETITION_REQUEST_PENDING_PAYMENT")
        self.assertEqual(email.context["link"], self.team.payment_link)
        self.assertEqual(self.team.status, TeamRequest.Status.PENDING_PAYMENT)
        request_payment.assert_not_called()
        self.assertFalse(Payment.objects.exists())

        url = urlsplit(email.context["link"])
        endpoint = url.path + "?" + url.query
        first = self.client.get(endpoint)
        self.assertEqual(first.status_code, 302)
        self.assertIn("A123", first.url)
        self.assertEqual(request_payment.call_args.kwargs["amount"], 120_000)

        verify.return_value = {"errors": {"code": -51}, "data": []}
        repeated = self.client.get(endpoint)
        self.assertEqual(repeated.url, first.url)
        self.assertEqual(request_payment.call_count, 1)

        Payment.objects.filter(authority="A123").update(
            created_at=timezone.now() - timedelta(minutes=31)
        )
        renewed = self.client.get(endpoint)
        self.assertEqual(renewed.status_code, 302)
        self.assertIn("A456", renewed.url)
        self.assertEqual(request_payment.call_count, 2)

        verify.return_value = {"data": {"code": 100, "ref_id": 123}}
        callback = "/api/payment/callback/"
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(callback, {"Authority": "A123", "Status": "OK"})
            self.client.get(callback, {"Authority": "A123", "Status": "OK"})
        self.client.get(callback, {"Authority": "A456", "Status": "NOK"})
        self.team.refresh_from_db()
        self.assertEqual(self.team.status, TeamRequest.Status.FINAL)
        self.assertEqual(Payment.objects.get(authority="A123").status, Payment.Status.SUCCESSFUL)
        self.assertEqual(Notification.objects.filter(template__code="COMPETITION_REQUEST_FINAL").count(), 1)

        paid = self.client.get(endpoint)
        self.assertEqual(paid.status_code, 302)
        self.assertIn("status=successful", paid.url)
        self.assertEqual(request_payment.call_count, 2)

    @patch("notification.tasks.send_notification_task.delay")
    @patch("payment.services._verify_payment")
    @patch("payment.services._request_payment")
    def test_old_email_reconciles_already_paid_authority(self, request_payment, verify, _send):
        self.team.status = TeamRequest.Status.PENDING_PAYMENT
        self.team.save(update_fields=["status"])
        Payment.objects.create(
            user=self.user, target_type=Payment.TargetType.COMPETITION,
            target_id=str(self.team.pk), amount=120_000, authority="AOLD",
            created_at=timezone.now() - timedelta(hours=1),
        )
        verify.return_value = {"data": {"code": 101, "ref_id": 42}}
        response = self.client.get("/api/payment/startpay/", {"authority": "AOLD"})
        self.assertEqual(response.status_code, 302)
        self.assertIn("status=successful", response.url)
        self.team.refresh_from_db()
        self.assertEqual(self.team.status, TeamRequest.Status.FINAL)
        request_payment.assert_not_called()

    @patch("payment.services._request_payment")
    def test_tampered_link_is_rejected(self, request_payment):
        response = self.client.get("/api/payment/startpay/", {"token": "invalid"})
        self.assertEqual(response.status_code, 404)
        request_payment.assert_not_called()

    @patch("notification.tasks.send_notification_task.delay")
    @patch("payment.services._request_payment")
    def test_auto_approval_sends_renewable_link(self, request_payment, _send):
        self.competition.requires_backoffice_approval = False
        self.competition.save(update_fields=["requires_backoffice_approval"])
        self.team.status = TeamRequest.Status.PENDING_APPROVAL
        self.team.save(update_fields=["status"])
        member = self.team.members.get()
        member.approval_token_hash = _hash_token("invite")
        member.save(update_fields=["approval_token_hash"])

        response = self.client.post(
            "/api/competitions/member/approve/",
            {"request_id": self.team.pk, "token": "invite", "accept": True},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.team.refresh_from_db()
        self.assertEqual(self.team.status, TeamRequest.Status.PENDING_PAYMENT)
        self.assertIn("token", parse_qs(urlsplit(self.team.payment_link).query))
        request_payment.assert_not_called()

    @patch("notification.tasks.send_notification_task.delay")
    @patch("payment.services._verify_payment", side_effect=requests.Timeout)
    @patch("payment.services._request_payment")
    def test_verification_timeout_prevents_second_charge(self, request_payment, verify, _send):
        backoffice_approve_request(self.team)
        self.team.refresh_from_db()
        Payment.objects.create(
            user=self.user, target_type=Payment.TargetType.COMPETITION,
            target_id=str(self.team.pk), amount=120_000, authority="AOLD",
            created_at=timezone.now() - timedelta(hours=1),
        )
        url = urlsplit(self.team.payment_link)
        response = self.client.get(url.path + "?" + url.query)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(Payment.objects.get(authority="AOLD").status, Payment.Status.PENDING)
        request_payment.assert_not_called()
