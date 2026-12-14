from rest_framework.generics import ListAPIView
from rest_framework.permissions import AllowAny

from .models import StaffMember
from .serializers import StaffMemberSerializer


class StaffListView(ListAPIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    filter_backends = []
    pagination_class = None
    serializer_class = StaffMemberSerializer
    queryset = (
        StaffMember.objects.filter(memberships__isnull=False)
        .distinct()
        .prefetch_related('memberships')
    )
