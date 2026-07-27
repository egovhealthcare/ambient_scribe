from django.utils import timezone

from ambient_scribe.models.scribe_quota import ScribeQuota
from ambient_scribe.models.scribe_request_log import ScribeRequestLog
from ambient_scribe.settings import plugin_settings
from ambient_scribe.utils import hash_string


def used(user=None, facility=None) -> int:
    """
    Sum of all token_usage values logged this month, scoped by user and/or facility.

    Explicit keyword args (not **kwargs) so a misspelled caller raises TypeError
    instead of silently under-counting on a money gate.
    """
    now = timezone.now()
    qs = ScribeRequestLog.objects.filter(
        created_date__year=now.year, created_date__month=now.month
    )
    if user is not None:
        qs = qs.filter(session__requested_by_id=user)
    if facility is not None:
        qs = qs.filter(session__requested_in_facility_id=facility)

    # ponytail: python-side sum; move to jsonb SQL / add a month-key-invalidated
    # cache only if the log grows large. isinstance guard: token_usage is a
    # schemaless JSONField — a non-numeric leaf must not crash the whole gate.
    return sum(
        sum(v for v in token_usage.values() if isinstance(v, (int, float)))
        for token_usage in qs.values_list("token_usage", flat=True)
    )


def check_quota(user, facility, endpoint, has_images) -> tuple[bool, str | None]:  # noqa: PLR0911 - explicit early returns are the point (reconciliation #12)
    facility_quota = ScribeQuota.objects.filter(user=None, facility=facility).first()
    if not facility_quota:
        return False, "Facility does not have a scribe quota."

    user_quota = ScribeQuota.objects.filter(user=user, facility=facility).first()
    if not user_quota:
        return False, "User does not have a scribe quota."

    tnc_hash = hash_string(plugin_settings.SCRIBE_TNC)
    if user_quota.tnc_hash != tnc_hash:
        return False, "User has not accepted the latest terms and conditions."

    if used(facility=facility.id) >= facility_quota.tokens:
        return False, "Facility has exceeded its scribe quota."

    if used(user=user.id, facility=facility.id) >= facility_quota.tokens_per_user:
        return False, "User has exceeded their scribe quota."

    if has_images and not (facility_quota.allow_ocr or user_quota.allow_ocr):
        return False, "OCR is not enabled for this user or facility."

    if endpoint == "transcribe":
        if not (facility_quota.allow_notes_scribe or user_quota.allow_notes_scribe):
            return False, "Transcript-only scribe is not enabled for this user or facility."
    elif not (facility_quota.allow_scribe or user_quota.allow_scribe):
        return False, "Scribe is not enabled for this user or facility."

    return True, None
