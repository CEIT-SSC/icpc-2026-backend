import json
from pathlib import Path

from django import forms
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from staff.models import Role, StaffMember, StaffMembership, Team


class Command(BaseCommand):
    help = 'Import the existing frontend roster and upload local portraits using Django storage.'

    def add_arguments(self, parser):
        parser.add_argument('roster', type=Path, help='JSON export of frontend staffTeams')
        parser.add_argument('--public-dir', type=Path, required=True)

    def handle(self, *args, **options):
        photo_root = (options['public_dir'] / 'staff').resolve()
        try:
            with options['roster'].open(encoding='utf-8') as file:
                teams = json.load(file)
            roster = {}
            for team in teams:
                team_id = Team(team['id'])
                for member in team['members']:
                    name = member['name'].strip()
                    quote = member.get('quote', '').strip()
                    photo = member.get('photo')
                    if not name or (photo and not photo.startswith('/staff/')):
                        raise ValueError(f'Invalid name or portrait path for {name!r}')
                    path = (photo_root / photo.removeprefix('/staff/')).resolve() if photo else None
                    if path and (not path.is_relative_to(photo_root) or not path.is_file()):
                        raise ValueError(f'Portrait for {name} is missing or outside public/staff')
                    fields, memberships = roster.setdefault(name, ((quote, path), {}))
                    if fields != (quote, path) or team_id in memberships:
                        raise ValueError(f'Conflicting rows for {name}')
                    memberships[team_id] = Role.LEAD if member.get('lead') else Role.MEMBER
        except (OSError, KeyError, TypeError, AttributeError, ValueError) as error:
            raise CommandError(f'Invalid roster: {error}') from error

        created = 0
        for name, ((quote, path), memberships) in roster.items():
            if StaffMember.objects.filter(name=name).exists():
                continue
            staff = StaffMember(name=name, quote=quote)
            try:
                if path:
                    uploaded = SimpleUploadedFile(path.name, path.read_bytes())
                    staff.image = forms.ImageField().clean(uploaded)
                staff.full_clean()
            except (OSError, ValidationError) as error:
                raise CommandError(f'Invalid staff entry for {name}: {error}') from error
            with transaction.atomic():
                staff.save()
                StaffMembership.objects.bulk_create([
                    StaffMembership(staff=staff, team=team, role=role)
                    for team, role in memberships.items()
                ])
            created += 1

        self.stdout.write(self.style.SUCCESS(f'Added {created} staff members, skipped {len(roster) - created}.'))
