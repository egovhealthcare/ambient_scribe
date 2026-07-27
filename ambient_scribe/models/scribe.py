from django.contrib.auth import get_user_model
from django.db import models

from care.emr.models.encounter import Encounter
from care.facility.models.facility import Facility
from care.utils.models.base import BaseModel

User = get_user_model()


# ponytail: kept as no-op stubs — historical migrations 0001 & 0004 import
# these names, removing them would break migration loading.
def validate_json_schema(value):
    pass


def validate_json_schema_meta(value):
    pass


class Scribe(BaseModel):
    class Status(models.TextChoices):
        ACTIVE = "active"
        COMMITTED = "committed"
        ABANDONED = "abandoned"

    # Explicit related_names: this plugin is designed to run alongside the
    # legacy care_scribe app during migration. Both declare a model named
    # Scribe, so the default reverse accessors (User.scribe_set etc.) collide
    # on the shared core models — see fields.E304.
    requested_by = models.ForeignKey(
        User, null=True, on_delete=models.SET_NULL, related_name="ambient_scribes"
    )
    requested_in_facility = models.ForeignKey(
        Facility, null=True, on_delete=models.SET_NULL, related_name="ambient_scribes"
    )
    requested_in_encounter = models.ForeignKey(
        Encounter, null=True, on_delete=models.SET_NULL, related_name="ambient_scribes"
    )

    transcript = models.JSONField(default=dict)
    ai_response = models.JSONField(null=True, blank=True, default=dict)
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.ACTIVE
    )

    config = models.JSONField(default=dict)
    outcomes = models.JSONField(default=dict)
    feedback = models.JSONField(default=dict)
    attested_at = models.DateTimeField(null=True, blank=True)
    committed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["requested_by", "-created_date"]),
        ]

    @property
    def audio_file_ids(self):
        from ambient_scribe.models.scribe_file import ScribeFile

        return ScribeFile.objects.filter(
            session=self,
            file_type=ScribeFile.FileType.SCRIBE_AUDIO,
            upload_completed=True,
        ).values_list("external_id", flat=True)

    @property
    def document_file_ids(self):
        from ambient_scribe.models.scribe_file import ScribeFile

        return ScribeFile.objects.filter(
            session=self,
            file_type=ScribeFile.FileType.SCRIBE_DOCUMENT,
            upload_completed=True,
        ).values_list("external_id", flat=True)

    def __str__(self):
        return f"Scribe {self.external_id} - {self.status}"
