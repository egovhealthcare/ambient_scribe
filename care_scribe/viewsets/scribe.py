from datetime import timedelta
from uuid import uuid4

from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.mixins import (
    CreateModelMixin,
    ListModelMixin,
    RetrieveModelMixin,
    UpdateModelMixin,
)
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import GenericViewSet

from care_scribe.models.scribe import Scribe
from care_scribe.models.scribe_file import ScribeFile
from care_scribe.models.scribe_request_log import ScribeRequestLog
from care_scribe.quota import check_quota
from care_scribe.serializers.scribe import (
    ScribeSessionCreateSerializer,
    ScribeSessionDetailSerializer,
    ScribeSessionListSerializer,
    ScribeSessionUpdateSerializer,
)
from care_scribe.tasks.scribe import JOB_LEASE_SECONDS, log_meta, run_inference


class Conflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "A conflicting inference is already in flight."
    default_code = "conflict"


def enqueue_inference(session, endpoint, payload):
    """Create a pending log row and dispatch the inference task on commit.

    Serialised on the session row (select_for_update) so two concurrent extract
    requests cannot both slip past the in-flight guard. The task is only fired
    after the transaction commits, so the pending row is always visible first.
    """
    with transaction.atomic():
        Scribe.objects.select_for_update().get(pk=session.pk)
        now = timezone.now()

        if endpoint == "extract":
            lease_cutoff = now - timedelta(seconds=JOB_LEASE_SECONDS)
            inflight = ScribeRequestLog.objects.filter(
                session=session, endpoint="extract"
            )
            if inflight.filter(status="pending").exists():
                raise Conflict("An extract job is already queued for this session.")
            if inflight.filter(
                status="running", modified_date__gte=lease_cutoff
            ).exists():
                raise Conflict("An extract job is already running for this session.")
            # Stale running row: previous worker presumed dead. Reclaim as failed.
            inflight.filter(status="running", modified_date__lt=lease_cutoff).update(
                status="failed", error="lease expired", modified_date=now
            )

        task_id = str(uuid4())
        ScribeRequestLog.objects.create(
            job_id=task_id,
            session=session,
            endpoint=endpoint,
            status="pending",
            request_payload=log_meta(payload),
            token_usage={},
        )

        def dispatch():
            try:
                run_inference.apply_async(
                    args=[str(session.external_id), endpoint, payload],
                    task_id=task_id,
                )
            except Exception as e:  # any dispatch failure must land in the log
                ScribeRequestLog.objects.filter(job_id=task_id).update(
                    status="failed", error=f"enqueue failed: {e}"
                )

        transaction.on_commit(dispatch)

    return task_id


def _get_own_session(user, session_id):
    if not session_id:
        raise ValidationError({"session_id": "session_id is required."})
    session = Scribe.objects.filter(external_id=session_id, requested_by=user).first()
    if not session:
        raise NotFound("Session not found.")
    if session.status != Scribe.Status.ACTIVE:
        raise ValidationError({"session_id": "Session is not active."})
    return session


class ScribeViewset(
    ListModelMixin,
    RetrieveModelMixin,
    CreateModelMixin,
    UpdateModelMixin,
    GenericViewSet,
):
    queryset = Scribe.objects.all().order_by("-created_date")
    lookup_field = "external_id"
    permission_classes = [IsAuthenticated]
    pagination_class = LimitOffsetPagination

    def get_queryset(self):
        return Scribe.objects.filter(requested_by=self.request.user).order_by(
            "-created_date"
        )

    def get_serializer_class(self):
        if self.action == "list":
            return ScribeSessionListSerializer
        if self.action == "create":
            return ScribeSessionCreateSerializer
        if self.action in ("update", "partial_update"):
            return ScribeSessionUpdateSerializer
        return ScribeSessionDetailSerializer


class TranscribeView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        data = request.data
        session = _get_own_session(request.user, data.get("session_id"))

        chunk_id = data.get("chunk_id")
        file_id = data.get("file_id")
        if not chunk_id or not file_id:
            raise ValidationError({"detail": "chunk_id and file_id are required."})

        audio = ScribeFile.objects.filter(
            session=session, external_id=file_id, upload_completed=True
        ).first()
        if not audio:
            raise ValidationError(
                {"file_id": "File does not belong to this session or upload is not complete."}
            )
        if not (audio.mime_type or "").startswith("audio/"):
            raise ValidationError({"file_id": "File is not an audio file."})

        ok, reason = check_quota(
            request.user, session.requested_in_facility, "transcribe", has_images=False
        )
        if not ok:
            raise ValidationError({"detail": reason})

        payload = {
            "chunk_id": chunk_id,
            "file_ids": [file_id],
            "context_tail": data.get("context_tail"),
            "language_hints": data.get("language_hints"),
        }
        job_id = enqueue_inference(session, "transcribe", payload)
        return Response({"job_id": job_id}, status=status.HTTP_202_ACCEPTED)


class ExtractView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        data = request.data
        session = _get_own_session(request.user, data.get("session_id"))

        # questionnaire_schema is required (the worker iterates it); validate at
        # the boundary so a bad request is a 400, not an opaque failed job.
        schema = data.get("questionnaire_schema")
        if not isinstance(schema, list) or not schema:
            raise ValidationError(
                {"questionnaire_schema": "A non-empty questionnaire_schema list is required."}
            )

        evidence = data.get("evidence") or []
        file_ids = []
        text_parts = []
        for item in evidence:
            item_type = item.get("type")
            if item_type in ("audio", "image"):
                fid = item.get("file_id")
                if not fid:
                    raise ValidationError(
                        {"evidence": "audio/image evidence must carry a file_id."}
                    )
                file_ids.append(str(fid))
            elif item_type == "text" and item.get("content"):
                text_parts.append(item["content"])

        found = {
            str(x)
            for x in ScribeFile.objects.filter(
                session=session, external_id__in=file_ids, upload_completed=True
            ).values_list("external_id", flat=True)
        }
        if set(file_ids) - found:
            raise ValidationError(
                {
                    "evidence": "Referenced file_ids do not belong to this session or upload is not complete."
                }
            )

        # has_images derives ONLY from stored mime_type, never the client type.
        has_images = ScribeFile.objects.filter(
            session=session, external_id__in=file_ids, mime_type__startswith="image/"
        ).exists()

        ok, reason = check_quota(
            request.user, session.requested_in_facility, "extract", has_images
        )
        if not ok:
            raise ValidationError({"detail": reason})

        payload = {
            "questionnaire_schema": schema,
            "prior_proposals": data.get("prior_proposals"),
            "file_ids": file_ids,
            "text": "\n".join(text_parts) if text_parts else None,
        }
        job_id = enqueue_inference(session, "extract", payload)
        return Response({"job_id": job_id}, status=status.HTTP_202_ACCEPTED)


class JobStatusView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, job_id):
        log = (
            ScribeRequestLog.objects.filter(job_id=job_id)
            .select_related("session")
            .first()
        )
        if not log or log.session.requested_by_id != request.user.id:
            raise NotFound("Job not found.")
        return Response(
            {
                "status": log.status,
                "result": log.response_payload,
                "error": log.error,
            }
        )
