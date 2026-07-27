from datetime import timedelta
from uuid import uuid4

from django.db import transaction
from django.db.models import (
    Count,
    IntegerField,
    OuterRef,
    Q,
    Subquery,
    Sum,
)
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce
from django.http import Http404
from django.utils import timezone
from django_filters import rest_framework as filters
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, ValidationError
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

from ambient_scribe.models.scribe import Scribe
from ambient_scribe.models.scribe_file import ScribeFile
from ambient_scribe.models.scribe_request_log import ScribeRequestLog
from ambient_scribe.quota import check_quota
from ambient_scribe.serializers.scribe import (
    ScribeRequestLogSerializer,
    ScribeSessionCreateSerializer,
    ScribeSessionDetailSerializer,
    ScribeSessionListSerializer,
    ScribeSessionUpdateSerializer,
)
from ambient_scribe.settings import plugin_settings
from ambient_scribe.tasks.scribe import JOB_LEASE_SECONDS, log_meta, run_inference
from ambient_scribe.viewsets.base import EMRErrorMixin

# The four modality buckets every token_usage row carries.
TOKEN_KEYS = ("input_text", "input_audio", "input_image", "output")


class Conflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "A conflicting inference is already in flight."
    default_code = "conflict"


def _token_sum_expression():
    """Sum the four modality buckets of a jsonb token_usage row, in SQL.

    Kept in the database rather than summed in Python so the history list stays
    one query regardless of page size.
    """
    total = None
    for key in TOKEN_KEYS:
        term = Coalesce(
            Cast(KeyTextTransform(key, "token_usage"), IntegerField()), 0
        )
        total = term if total is None else total + term
    return total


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
        raise Http404("Session not found.")
    if session.status != Scribe.Status.ACTIVE:
        raise ValidationError({"session_id": "Session is not active."})
    return session


class ScribeSessionFilter(filters.FilterSet):
    """History filters (spec H3)."""

    status = filters.CharFilter(field_name="status")
    facility = filters.CharFilter(field_name="requested_in_facility__external_id")
    encounter = filters.CharFilter(field_name="requested_in_encounter__external_id")
    created_after = filters.IsoDateTimeFilter(
        field_name="created_date", lookup_expr="gte"
    )
    created_before = filters.IsoDateTimeFilter(
        field_name="created_date", lookup_expr="lte"
    )

    class Meta:
        model = Scribe
        fields = ["status", "facility", "encounter"]


class ScribeViewset(
    EMRErrorMixin,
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
    filter_backends = [DjangoFilterBackend]
    filterset_class = ScribeSessionFilter

    def get_queryset(self):
        """Own sessions, annotated with the aggregates the history list shows.

        Cross-user visibility is deliberately limited to staff (`?scope=all`).
        Facility-admin visibility (spec H4) is NOT implemented here: letting a
        facility admin read other clinicians' transcripts is a privacy
        escalation, not a queryset tweak, and is still an open product question.
        Widening this filter is the one change that must not be made casually.
        """
        qs = Scribe.objects.all()

        scope = self.request.query_params.get("scope")
        if scope == "all":
            if not self.request.user.is_staff:
                raise Http404("Session not found.")
        else:
            qs = qs.filter(requested_by=self.request.user)

        logs = ScribeRequestLog.objects.filter(session=OuterRef("pk"))
        token_total = (
            logs.values("session")
            .annotate(total=Sum(_token_sum_expression()))
            .values("total")[:1]
        )
        latest_model = logs.exclude(model_version="").order_by("-created_date").values(
            "model_version"
        )[:1]

        return (
            qs.select_related(
                "requested_by", "requested_in_facility", "requested_in_encounter"
            )
            .annotate(
                total_tokens=Coalesce(
                    Subquery(token_total, output_field=IntegerField()), 0
                ),
                model_version=Subquery(latest_model),
                call_count=Count("logs", distinct=True),
                failed_count=Count(
                    "logs", filter=Q(logs__status="failed"), distinct=True
                ),
            )
            .order_by("-created_date")
        )

    def get_serializer_class(self):
        if self.action == "list":
            return ScribeSessionListSerializer
        if self.action == "create":
            return ScribeSessionCreateSerializer
        if self.action in ("update", "partial_update"):
            return ScribeSessionUpdateSerializer
        return ScribeSessionDetailSerializer

    @action(detail=True, methods=["get"], url_path="logs")
    def logs(self, request, external_id=None):
        """Every AI call made for this session, oldest first (spec O1-O5).

        The data was always captured — ScribeRequestLog has recorded endpoint,
        model, per-modality tokens, duration, error and schema_hash from the
        start. There was simply no way to read it. Owner-scoped via
        get_queryset(), so this cannot leak another clinician's trace.
        """
        session = self.get_object()
        rows = ScribeRequestLog.objects.filter(session=session).order_by("created_date")
        return Response(
            {"results": ScribeRequestLogSerializer(rows, many=True).data}
        )


class TranscribeView(EMRErrorMixin, APIView):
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


class ExtractView(EMRErrorMixin, APIView):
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
            # Per-questionnaire prompt override (spec 7.6). The client sends only
            # a SLUG; the prompt text itself is resolved from server config. A
            # client-supplied prompt would be a prompt-injection vector straight
            # into a clinical form, so the text never crosses the wire (A4).
            "prompt": _prompt_override(data.get("questionnaire_slug")),
        }
        job_id = enqueue_inference(session, "extract", payload)
        return Response({"job_id": job_id}, status=status.HTTP_202_ACCEPTED)


def _prompt_override(slug):
    if not slug:
        return None
    overrides = plugin_settings.SCRIBE_EXTRACT_PROMPT_OVERRIDES or {}
    if isinstance(overrides, str):
        # Config may arrive as a JSON string from the environment.
        import json

        try:
            overrides = json.loads(overrides or "{}")
        except ValueError:
            return None
    return overrides.get(str(slug))


class ResolveView(EMRErrorMixin, APIView):
    """Terminology re-rank (spec V1).

    The valueset expand endpoint ranks by trigram similarity, which is not
    clinical relevance. When lexical matching cannot pick a candidate with
    confidence, the client sends the spoken term, the sentence it came from, and
    the candidate list; the model picks one or explicitly answers NONE.

    Batched: one call resolves every ambiguous term in a fill, rather than one
    round trip per term.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not plugin_settings.SCRIBE_RESOLVE_ENABLED:
            raise ValidationError({"detail": "Terminology resolution is disabled."})

        data = request.data
        session = _get_own_session(request.user, data.get("session_id"))

        items = data.get("items")
        if not isinstance(items, list) or not items:
            raise ValidationError({"items": "A non-empty items list is required."})
        if len(items) > 50:
            raise ValidationError({"items": "At most 50 items per resolve call."})

        cleaned = []
        for item in items:
            if not isinstance(item, dict):
                raise ValidationError({"items": "Each item must be an object."})
            term = (item.get("term") or "").strip()
            candidates = item.get("candidates")
            if not term or not isinstance(candidates, list) or not candidates:
                raise ValidationError(
                    {"items": "Each item needs a term and a non-empty candidates list."}
                )
            cleaned.append(
                {
                    "term": term,
                    "context": (item.get("context") or "")[:500],
                    "candidates": [str(c)[:200] for c in candidates[:10]],
                }
            )

        ok, reason = check_quota(
            request.user, session.requested_in_facility, "resolve", has_images=False
        )
        if not ok:
            raise ValidationError({"detail": reason})

        job_id = enqueue_inference(session, "resolve", {"items": cleaned})
        return Response({"job_id": job_id}, status=status.HTTP_202_ACCEPTED)


class JobStatusView(EMRErrorMixin, APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, job_id):
        log = (
            ScribeRequestLog.objects.filter(job_id=job_id)
            .select_related("session")
            .first()
        )
        if not log or log.session.requested_by_id != request.user.id:
            raise Http404("Job not found.")
        return Response(
            {
                "status": log.status,
                "result": log.response_payload,
                "error": log.error,
            }
        )
