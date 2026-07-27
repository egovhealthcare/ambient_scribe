from datetime import timedelta

from django.conf import settings
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from ambient_scribe.models.scribe_file import ScribeFile

UPLOAD_URL_TTL_SECONDS = 60 * 60


class ScribeFileUploadCreateSerializer(serializers.ModelSerializer):
    file_id = serializers.UUIDField(source="external_id", read_only=True)
    upload_url = serializers.CharField(read_only=True)
    expires_at = serializers.DateTimeField(read_only=True)
    mime = serializers.CharField(source="mime_type")
    original_name = serializers.CharField(write_only=True)
    length = serializers.DecimalField(
        write_only=True, required=False, max_digits=20, decimal_places=2
    )

    class Meta:
        model = ScribeFile
        fields = (
            "file_id",
            "name",
            "original_name",
            "mime",
            "length",
            "upload_url",
            "expires_at",
        )
        extra_kwargs = {"name": {"write_only": True}}

    def validate(self, attrs):
        mime_type = attrs.get("mime_type")
        if mime_type not in settings.ALLOWED_MIME_TYPES:
            raise ValidationError({"mime": "Invalid File Type"})
        # Audio needs its length: the transcribe output-token cap is derived from
        # meta["length"]. Without it the worker cannot bound the response.
        if mime_type.startswith("audio/") and attrs.get("length") is None:
            raise ValidationError({"length": "length is required for audio files."})
        return attrs

    def create(self, validated_data):
        length = validated_data.pop("length", None)
        mime_type = validated_data["mime_type"]
        validated_data["internal_name"] = validated_data.pop("original_name")
        validated_data["file_type"] = (
            ScribeFile.FileType.SCRIBE_AUDIO
            if mime_type.startswith("audio/")
            else ScribeFile.FileType.SCRIBE_DOCUMENT
        )
        if length is not None:
            validated_data["meta"] = {"length": int(length * 1000)}

        file_obj: ScribeFile = super().create(validated_data)
        # Return-only: never persisted on the row.
        file_obj.upload_url = file_obj.files_manager.signed_url(
            file_obj, mime_type=mime_type
        )
        file_obj.expires_at = timezone.now() + timedelta(seconds=UPLOAD_URL_TTL_SECONDS)
        return file_obj


class ScribeFileUploadUpdateSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="external_id", read_only=True)
    length = serializers.SerializerMethodField()
    read_signed_url = serializers.SerializerMethodField()

    def get_length(self, obj):
        return obj.meta.get("length", 0)

    def get_read_signed_url(self, obj):
        return obj.files_manager.read_signed_url(obj)

    class Meta:
        model = ScribeFile
        fields = (
            "id",
            "name",
            "upload_completed",
            "internal_name",
            "read_signed_url",
            "mime_type",
            "length",
        )
        read_only_fields = (
            "id",
            "name",
            "internal_name",
            "read_signed_url",
            "mime_type",
            "length",
        )
