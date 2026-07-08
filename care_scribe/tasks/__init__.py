from celery import Celery, current_app
from celery.schedules import crontab

from care_scribe.tasks.scribe import purge_content


@current_app.on_after_finalize.connect
def setup_periodic_tasks(sender: Celery, **kwargs):
    sender.add_periodic_task(
        crontab(hour="1", minute="0"),
        purge_content.s(),
        name="scribe_purge_content",
    )
