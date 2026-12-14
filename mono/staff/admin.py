from django.contrib import admin

from .models import StaffMember, StaffMembership


class StaffMembershipInline(admin.TabularInline):
    model = StaffMembership
    min_num = 1
    extra = 0

    def get_formset(self, request, obj=None, **kwargs):
        return super().get_formset(request, obj, validate_min=True, **kwargs)


@admin.register(StaffMember)
class StaffMemberAdmin(admin.ModelAdmin):
    inlines = [StaffMembershipInline]
    list_display = ['name', 'teams']
    list_filter = ['memberships__team']
    search_fields = ['name']

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related('memberships')

    @admin.display(description='Teams')
    def teams(self, staff):
        return ', '.join(membership.get_team_display() for membership in staff.memberships.all())
