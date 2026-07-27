from celery import Celery, current_app
from celery.schedules import crontab

from ambient_scribe.tasks.scribe import reap_stale_jobs, run_inference

__all__ = ["run_inference", "reap_stale_jobs"]


@current_app.on_after_finalize.connect
def setup_periodic_tasks(sender: Celery, **kwargs):
    # Backstop sweeper for jobs whose worker died without a terminal result and
    # were never recovered by acks_late redelivery. Runs often; the task itself
    # only touches rows older than the lease, so a tight interval is cheap and
    # bounds how long a client can poll a dead job.
    sender.add_periodic_task(
        crontab(minute="*/5"),
        reap_stale_jobs.s(),
        name="scribe_reap_stale_jobs",
    )
