from pathlib import Path
from uuid import uuid4

from django.core.validators import FileExtensionValidator
from django.db import models


class Team(models.TextChoices):
    SECRETARY = 'secretary', 'دبیر رویداد'
    TECHNICAL = 'technical', 'فنی'
    MARKETING = 'marketing', 'بازاریابی'
    GRAPHICS = 'graphics', 'گرافیک و طراحی'
    MEDIA = 'media', 'رسانه'
    DECORATION = 'decoration', 'تزئینات'
    EXECUTIVE = 'executive', 'اجرایی'
    SITE = 'site', 'سایت'


class Role(models.TextChoices):
    MEMBER = 'member', 'عضو'
    LEAD = 'lead', 'سرپرست'


def portrait_path(_instance, filename):
    return f'staff/{uuid4().hex}{Path(filename).suffix.lower()}'


class StaffMember(models.Model):
    name = models.CharField(max_length=100)
    image = models.ImageField(
        upload_to=portrait_path,
        validators=[FileExtensionValidator(['jpg', 'jpeg', 'png', 'webp'])],
        blank=True,
    )
    quote = models.CharField(max_length=240, blank=True)

    class Meta:
        ordering = ['name', 'pk']

    def __str__(self):
        return self.name


class StaffMembership(models.Model):
    staff = models.ForeignKey(
        StaffMember, related_name='memberships', on_delete=models.CASCADE,
    )
    team = models.CharField(max_length=16, choices=Team.choices)
    role = models.CharField(max_length=6, choices=Role.choices, default=Role.MEMBER)

    class Meta:
        ordering = ['team']
        constraints = [
            models.UniqueConstraint(fields=['staff', 'team'], name='unique_staff_team'),
        ]
