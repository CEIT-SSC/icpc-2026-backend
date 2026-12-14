from io import BytesIO
from tempfile import TemporaryDirectory

from PIL import Image
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from .models import Role, StaffMember, Team


class StaffRosterTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_superuser('staff@example.com', 'test-password')
        self.client.force_login(user)
        self.admin_url = reverse('admin:staff_staffmember_add')
        self.fields = {
            'name': 'معین عنایتی',
            'quote': 'بیسکویت رنگارنگ',
            'memberships-TOTAL_FORMS': '2',
            'memberships-INITIAL_FORMS': '0',
            'memberships-0-team': Team.TECHNICAL,
            'memberships-0-role': Role.LEAD,
            'memberships-1-team': Team.SITE,
            'memberships-1-role': Role.MEMBER,
        }

    def test_admin_upload_and_public_roster_with_per_team_roles(self):
        image_bytes = BytesIO()
        Image.new('RGB', (8, 8)).save(image_bytes, format='JPEG')
        with TemporaryDirectory() as media, self.settings(
            MEDIA_ROOT=media,
            MEDIA_URL='/media/',
            STORAGES={
                'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
                'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
            },
        ):
            response = self.client.post(self.admin_url, {
                **self.fields,
                'image': SimpleUploadedFile('portrait.jpg', image_bytes.getvalue(), 'image/jpeg'),
            })
            self.assertEqual(response.status_code, 302)
            staff = StaffMember.objects.get()
            self.assertTrue(staff.image.name.startswith('staff/'))
            self.assertTrue(staff.image.storage.exists(staff.image.name))
            self.client.logout()
            public_url = reverse('staff-list')
            self.assertEqual(self.client.get(public_url).json(), [{
                'id': staff.pk,
                'name': 'معین عنایتی',
                'quote': 'بیسکویت رنگارنگ',
                'image': f'http://testserver/media/{staff.image.name}',
                'memberships': [
                    {'team': 'site', 'role': 'member'},
                    {'team': 'technical', 'role': 'lead'},
                ],
            }])
            self.assertEqual(self.client.post(public_url, {}).status_code, 405)

    def test_admin_requires_a_team_and_rejects_duplicate_memberships(self):
        response = self.client.post(self.admin_url, {
            **self.fields, 'memberships-TOTAL_FORMS': '0',
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(StaffMember.objects.exists())
        response = self.client.post(self.admin_url, {
            **self.fields, 'memberships-1-team': Team.TECHNICAL,
        })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(StaffMember.objects.exists())
