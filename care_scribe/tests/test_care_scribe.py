"""Tests for `care_scribe` package."""

from care.utils.tests.base import CareAPITestBase
from care_scribe.models.scribe import Scribe
from care_scribe.models.scribe_quota import ScribeQuota
from care_scribe.models.scribe_request_log import ScribeRequestLog
from care_scribe.settings import plugin_settings
from care_scribe.utils import hash_string


class ScribeExtractQuotaGateTest(CareAPITestBase):
    # ponytail: one test covering the money/security gate; happy-path covered manually
    def test_extract_blocked_when_facility_quota_exhausted(self):
        user = self.create_user()
        facility = self.create_facility(user=user)

        # Facility quota with tokens=0 -> used(0) >= 0 -> exhausted.
        ScribeQuota.objects.create(
            facility=facility, user=None, tokens=0, tokens_per_user=0
        )
        ScribeQuota.objects.create(
            user=user,
            facility=facility,
            tokens=1000,
            tokens_per_user=1000,
            tnc_hash=hash_string(plugin_settings.SCRIBE_TNC),
        )

        session = Scribe.objects.create(
            requested_by=user,
            requested_in_facility=facility,
            status=Scribe.Status.ACTIVE,
        )

        self.client.force_authenticate(user=user)
        before = ScribeRequestLog.objects.filter(
            session=session, status="pending"
        ).count()

        response = self.client.post(
            "/api/care_scribe/scribe/extract",
            data={
                "session_id": str(session.external_id),
                # Valid non-empty schema so the request passes input validation
                # and actually reaches (and is blocked by) the quota gate.
                "questionnaire_schema": [{"fields": []}],
                "evidence": [],
            },
            format="json",
        )

        self.assertGreaterEqual(response.status_code, 400)
        self.assertLess(response.status_code, 500)

        after = ScribeRequestLog.objects.filter(
            session=session, status="pending"
        ).count()
        self.assertEqual(before, after)
