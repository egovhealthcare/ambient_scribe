from django.urls import path
from rest_framework.routers import DefaultRouter

from ambient_scribe.viewsets.scribe import (
    ExtractView,
    JobStatusView,
    ResolveView,
    ScribeViewset,
    TranscribeView,
)
from ambient_scribe.viewsets.scribe_file import FileUploadViewSet
from ambient_scribe.viewsets.scribe_quota import ScribeQuotaViewSet

router = DefaultRouter()
router.register("scribe/sessions", ScribeViewset)
router.register("quota", ScribeQuotaViewSet)

files_list = FileUploadViewSet.as_view({"post": "create"})
files_detail = FileUploadViewSet.as_view({"get": "retrieve", "patch": "partial_update"})

urlpatterns = [
    *router.urls,
    path("scribe/transcribe", TranscribeView.as_view()),
    path("scribe/extract", ExtractView.as_view()),
    path("scribe/resolve", ResolveView.as_view()),
    path("scribe/jobs/<str:job_id>", JobStatusView.as_view()),
    path(
        "scribe/sessions/<uuid:session_external_id>/files",
        files_list,
    ),
    path(
        "scribe/sessions/<uuid:session_external_id>/files/<uuid:external_id>",
        files_detail,
    ),
]
