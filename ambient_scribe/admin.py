from django.contrib import admin

from ambient_scribe.models.scribe_quota import ScribeQuota
from ambient_scribe.models.scribe import Scribe
from ambient_scribe.models.scribe_file import ScribeFile
from ambient_scribe.models.scribe_request_log import ScribeRequestLog

@admin.register(Scribe)
class ScribeAdmin(admin.ModelAdmin):
    search_fields = ["requested_by__username", "external_id", "status"]


@admin.register(ScribeFile)
class ScribeFileAdmin(admin.ModelAdmin):
    search_fields = ["file_type", "uploaded_by__username"]

@admin.register(ScribeQuota)
class ScribeQuotaAdmin(admin.ModelAdmin):
    search_fields = ["user__username", "facility__name"]

@admin.register(ScribeRequestLog)
class ScribeRequestLogAdmin(admin.ModelAdmin):
    search_fields = ["job_id", "endpoint", "session__external_id"]
    list_filter = ["endpoint", "status"]
