"""Tests for `ambient_scribe` package."""

from datetime import timedelta
from unittest import mock
from uuid import uuid4

from django.utils import timezone

from care.utils.tests.base import CareAPITestBase
from ambient_scribe.models.scribe import Scribe
from ambient_scribe.models.scribe_quota import ScribeQuota
from ambient_scribe.models.scribe_request_log import ScribeRequestLog
from ambient_scribe.settings import plugin_settings
from ambient_scribe.tasks.scribe import (
    JOB_LEASE_SECONDS,
    reap_stale_jobs,
    run_inference,
)
from ambient_scribe.utils import hash_string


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
            "/api/ambient_scribe/scribe/extract",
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


class ScribeJobReliabilityTest(CareAPITestBase):
    """Guards the enqueue-and-poll reliability floor: a job whose worker vanished
    must reach a terminal state, and a live job must never be double-run."""

    def _session(self):
        user = self.create_user()
        facility = self.create_facility(user=user)
        return Scribe.objects.create(
            requested_by=user,
            requested_in_facility=facility,
            status=Scribe.Status.ACTIVE,
        )

    def _log(self, session, status, job_id=None, age_seconds=0):
        log = ScribeRequestLog.objects.create(
            job_id=job_id or str(uuid4()),
            session=session,
            endpoint="transcribe",
            status=status,
            token_usage={},
        )
        # modified_date is the lease clock; set it explicitly (bypassing auto_now).
        stamp = timezone.now() - timedelta(seconds=age_seconds)
        ScribeRequestLog.objects.filter(pk=log.pk).update(modified_date=stamp)
        return ScribeRequestLog.objects.get(pk=log.pk)

    def test_reaper_fails_only_jobs_past_the_lease(self):
        session = self._session()
        stale = self._log(session, "running", age_seconds=JOB_LEASE_SECONDS + 60)
        fresh = self._log(session, "running", age_seconds=10)
        stale_pending = self._log(session, "pending", age_seconds=JOB_LEASE_SECONDS + 60)
        done = self._log(session, "done", age_seconds=JOB_LEASE_SECONDS + 60)

        reaped = reap_stale_jobs()

        self.assertEqual(reaped, 2)
        self.assertEqual(ScribeRequestLog.objects.get(pk=stale.pk).status, "failed")
        self.assertEqual(
            ScribeRequestLog.objects.get(pk=stale_pending.pk).status, "failed"
        )
        self.assertEqual(ScribeRequestLog.objects.get(pk=fresh.pk).status, "running")
        self.assertEqual(ScribeRequestLog.objects.get(pk=done.pk).status, "done")

    @mock.patch("ambient_scribe.tasks.scribe.call_provider")
    def test_finished_job_redelivery_returns_cached_without_recalling(self, provider):
        session = self._session()
        job_id = str(uuid4())
        cached = {"text": "already transcribed"}
        log = self._log(session, "done", job_id=job_id)
        ScribeRequestLog.objects.filter(pk=log.pk).update(response_payload=cached)

        result = run_inference.apply(
            args=[str(session.external_id), "transcribe", {}], task_id=job_id
        ).get()

        self.assertEqual(result, cached)
        provider.assert_not_called()

    @mock.patch("ambient_scribe.tasks.scribe.call_provider")
    def test_fresh_duplicate_of_running_job_does_not_double_run(self, provider):
        session = self._session()
        job_id = str(uuid4())
        # A row already "running" with a fresh lease and no redelivery flag: another
        # worker is genuinely on it, so this delivery must stand down.
        self._log(session, "running", job_id=job_id, age_seconds=5)

        result = run_inference.apply(
            args=[str(session.external_id), "transcribe", {}], task_id=job_id
        ).get()

        self.assertIsNone(result)
        provider.assert_not_called()
