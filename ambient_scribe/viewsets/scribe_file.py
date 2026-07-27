from django.http import Http404
from rest_framework.mixins import CreateModelMixin, RetrieveModelMixin, UpdateModelMixin
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import GenericViewSet

from ambient_scribe.models.scribe import Scribe
from ambient_scribe.models.scribe_file import ScribeFile
from ambient_scribe.serializers.scribe_file import (
    ScribeFileUploadCreateSerializer,
    ScribeFileUploadUpdateSerializer,
)
from ambient_scribe.viewsets.base import EMRErrorMixin


class FileUploadViewSet(
    EMRErrorMixin,
    CreateModelMixin,
    RetrieveModelMixin,
    UpdateModelMixin,
    GenericViewSet,
):
    permission_classes = [IsAuthenticated]
    lookup_field = "external_id"

    def get_serializer_class(self):
        if self.action == "create":
            return ScribeFileUploadCreateSerializer
        return ScribeFileUploadUpdateSerializer

    def get_session(self):
        session = Scribe.objects.filter(
            external_id=self.kwargs["session_external_id"],
            requested_by=self.request.user,
        ).first()
        if not session:
            raise Http404("Session not found.")
        return session

    def get_queryset(self):
        return (
            ScribeFile.objects.filter(session=self.get_session())
            .select_related("uploaded_by")
            .order_by("-created_date")
        )

    def perform_create(self, serializer):
        serializer.save(session=self.get_session(), uploaded_by=self.request.user)
