from rest_framework import serializers

from .models import StaffMember, StaffMembership


class StaffMembershipSerializer(serializers.ModelSerializer):
    class Meta:
        model = StaffMembership
        fields = ['team', 'role']


class StaffMemberSerializer(serializers.ModelSerializer):
    image = serializers.ImageField(read_only=True, allow_null=True)
    memberships = StaffMembershipSerializer(many=True, read_only=True)

    class Meta:
        model = StaffMember
        fields = ['id', 'name', 'image', 'quote', 'memberships']
