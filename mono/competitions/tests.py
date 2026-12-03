from html import escape
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from notification.models import Notification
from notification.tasks import send_notification_task

from .models import Competition, CompetitionFieldConfig, TeamMember, TeamRequest
from .services import submit_team_request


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
