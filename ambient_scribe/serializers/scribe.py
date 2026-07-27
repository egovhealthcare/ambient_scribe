from django.utils import timezone
from rest_framework import serializers

from care.emr.models.encounter import Encounter
from care.emr.models.organization import FacilityOrganizationUser
from care.facility.models.facility import Facility
from care.users.models import User
from ambient_scribe.models.scribe import Scribe
from ambient_scribe.models.scribe_request_log import ScribeRequestLog
from ambient_scribe.settings import plugin_settings


class ScribeUserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["first_name", "username", "last_name", "read_profile_picture_url"]


class ScribeRequestLogSerializer(serializers.ModelSerializer):
    """One AI call, as rendered in the session trace (spec O1-O5).

    ``response_payload`` is returned in full. The AI-call trace is EMR audit and
    is retained for the life of the record; access is owner-scoped at the viewset
    (staff may read across users via ``?scope=all`` for audit).
    """

    id = serializers.UUIDField(source="external_id", read_only=True)
    schema_hash = serializers.SerializerMethodField()

    class Meta:
        model = ScribeRequestLog
        fields = [
            "id",
            "job_id",
            "endpoint",
            "status",
            "model_version",
            "request_payload",
            "response_payload",
            "token_usage",
            "duration_ms",
            "error",
            "created_date",
            "modified_date",
            "schema_hash",
        ]

    def get_schema_hash(self, obj) -> str | None:
        # Surfaced on its own (O5): this is how you tell "the questionnaire
        # changed" apart from "the model got worse".
        return (obj.request_payload or {}).get("schema_hash")


class ScribeSessionListSerializer(serializers.ModelSerializer):
    """Row in the history list (spec H1). Aggregates are annotated by the viewset."""

    id = serializers.UUIDField(source="external_id", read_only=True)
    facility = serializers.SerializerMethodField()
    encounter = serializers.SerializerMethodField()
    requested_by = ScribeUserSerializer(read_only=True)
    total_tokens = serializers.IntegerField(read_only=True, default=0)
    call_count = serializers.IntegerField(read_only=True, default=0)
    failed_count = serializers.IntegerField(read_only=True, default=0)
    model_version = serializers.CharField(read_only=True, default="")

    class Meta:
        model = Scribe
        fields = [
            "id",
            "status",
            "created_date",
            "committed_at",
            "facility",
            "encounter",
            "requested_by",
            "total_tokens",
            "call_count",
            "failed_count",
            "model_version",
        ]

    def get_facility(self, obj) -> dict | None:
        f = obj.requested_in_facility
        return {"id": str(f.external_id), "name": f.name} if f else None

    def get_encounter(self, obj) -> dict | None:
        e = obj.requested_in_encounter
        return {"id": str(e.external_id)} if e else None


class ScribeSessionDetailSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="external_id", read_only=True)
    updated_at = serializers.DateTimeField(source="modified_date", read_only=True)
    facility = serializers.SerializerMethodField()
    encounter = serializers.SerializerMethodField()

    class Meta:
        model = Scribe
        fields = [
            "id",
            "status",
            "config",
            "transcript",
            "ai_response",
            "outcomes",
            "feedback",
            "facility",
            "encounter",
            "created_date",
            "committed_at",
            "updated_at",
        ]

    def get_facility(self, obj) -> dict | None:
        f = obj.requested_in_facility
        return {"id": str(f.external_id), "name": f.name} if f else None

    def get_encounter(self, obj) -> dict | None:
        e = obj.requested_in_encounter
        return {"id": str(e.external_id)} if e else None


class ScribeSessionCreateSerializer(serializers.ModelSerializer):
    attestation = serializers.BooleanField(write_only=True)
    facility_id = serializers.CharField(write_only=True)
    # Optional: lets history deep-link an encounter to the sessions that touched
    # it (spec H5). The column already existed but nothing ever populated it.
    encounter_id = serializers.CharField(write_only=True, required=False, allow_null=True)

    class Meta:
        model = Scribe
        fields = ["attestation", "facility_id", "encounter_id"]

    def validate_attestation(self, value):
        if not value:
            raise serializers.ValidationError(
                "Attestation is required to start a scribe session."
            )
        return value

    def validate(self, attrs):
        user = self.context["request"].user
        facility = Facility.objects.filter(external_id=attrs["facility_id"]).first()
        if not facility:
            raise serializers.ValidationError({"facility_id": "Invalid facility ID"})
        if not FacilityOrganizationUser.objects.filter(
            user=user, organization__facility=facility
        ).exists():
            raise serializers.ValidationError(
                {"facility_id": "User does not belong to the facility."}
            )
        attrs["facility"] = facility

        encounter_id = attrs.get("encounter_id")
        if encounter_id:
            encounter = Encounter.objects.filter(
                external_id=encounter_id, facility=facility
            ).first()
            if not encounter:
                raise serializers.ValidationError(
                    {"encounter_id": "Encounter not found in this facility."}
                )
            attrs["encounter"] = encounter
        return attrs

    def create(self, validated_data):
        user = self.context["request"].user
        return Scribe.objects.create(
            requested_by=user,
            requested_in_facility=validated_data["facility"],
            requested_in_encounter=validated_data.get("encounter"),
            attested_at=timezone.now(),
            config={"poll_ms": plugin_settings.SCRIBE_POLL_MS},
        )

    def to_representation(self, instance):
        return ScribeSessionDetailSerializer(instance, context=self.context).data


class ScribeSessionUpdateSerializer(serializers.ModelSerializer):
    """Accepts the terminal status plus the acceptance outcomes / feedback the
    client reports back on commit (spec E2/E3). Those two columns already
    existed; nothing ever wrote to them."""

    class Meta:
        model = Scribe
        fields = ["status", "outcomes", "feedback"]

    def validate_status(self, value):
        if value not in (Scribe.Status.COMMITTED, Scribe.Status.ABANDONED):
            raise serializers.ValidationError(
                "Status can only be set to committed or abandoned."
            )
        return value

    def validate_outcomes(self, value):
        if value is not None and not isinstance(value, dict):
            raise serializers.ValidationError("outcomes must be an object.")
        return value

    def validate_feedback(self, value):
        if value is not None and not isinstance(value, dict):
            raise serializers.ValidationError("feedback must be an object.")
        return value

    def update(self, instance, validated_data):
        if validated_data.get("status") == Scribe.Status.COMMITTED:
            instance.committed_at = timezone.now()
        return super().update(instance, validated_data)

    def to_representation(self, instance):
        return ScribeSessionDetailSerializer(instance, context=self.context).data
