from care.utils.models.base import BaseModel
from django.db import models

from ambient_scribe.models.scribe import Scribe


class ScribeRequestLog(BaseModel):
    job_id = models.CharField(max_length=64, unique=True)
    session = models.ForeignKey(Scribe, on_delete=models.CASCADE, related_name="logs")
    endpoint = models.CharField(max_length=16)
    status = models.CharField(max_length=10, default="pending")
    model_version = models.CharField(max_length=64, blank=True)
    request_payload = models.JSONField(default=dict)
    response_payload = models.JSONField(null=True, blank=True)
    token_usage = models.JSONField(default=dict)
    duration_ms = models.IntegerField(null=True, blank=True)
    error = models.TextField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["session", "created_date"]),
            models.Index(fields=["session", "endpoint", "status"]),
        ]

    def __str__(self):
        return f"ScribeRequestLog {self.job_id} - {self.endpoint} - {self.status}"
