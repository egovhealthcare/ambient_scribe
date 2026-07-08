from django.utils import timezone
from rest_framework import serializers

from care.emr.models.organization import FacilityOrganizationUser
from care.facility.models.facility import Facility
from care.users.models import User
from care_scribe.models.scribe import Scribe
from care_scribe.settings import plugin_settings


class ScribeUserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ["first_name", "username", "last_name", "read_profile_picture_url"]


class ScribeSessionListSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="external_id", read_only=True)

    class Meta:
        model = Scribe
        fields = ["id", "status", "created_date", "committed_at"]


class ScribeSessionDetailSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="external_id", read_only=True)
    updated_at = serializers.DateTimeField(source="modified_date", read_only=True)

    class Meta:
        model = Scribe
        fields = [
            "id",
            "status",
            "config",
            "transcript",
            "ai_response",
            "outcomes",
            "updated_at",
        ]


class ScribeSessionCreateSerializer(serializers.ModelSerializer):
    attestation = serializers.BooleanField(write_only=True)
    facility_id = serializers.CharField(write_only=True)

    class Meta:
        model = Scribe
        fields = ["attestation", "facility_id"]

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
        return attrs

    def create(self, validated_data):
        user = self.context["request"].user
        return Scribe.objects.create(
            requested_by=user,
            requested_in_facility=validated_data["facility"],
            attested_at=timezone.now(),
            config={"poll_ms": plugin_settings.SCRIBE_POLL_MS},
        )

    def to_representation(self, instance):
        return ScribeSessionDetailSerializer(instance, context=self.context).data


class ScribeSessionUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Scribe
        fields = ["status", "outcomes", "feedback"]

    def validate_status(self, value):
        if value not in (Scribe.Status.COMMITTED, Scribe.Status.ABANDONED):
            raise serializers.ValidationError(
                "Status can only be set to committed or abandoned."
            )
        return value

    def update(self, instance, validated_data):
        if validated_data.get("status") == Scribe.Status.COMMITTED:
            instance.committed_at = timezone.now()
        return super().update(instance, validated_data)

    def to_representation(self, instance):
        return ScribeSessionDetailSerializer(instance, context=self.context).data
