from datetime import datetime

from apscheduler.schedulers.asyncio import AsyncIOScheduler

import timeutils
from database import Database
from .cleanup import cleanup_old_data
from .monitor import Monitor
from .schedule_autofill import ensure_two_months_schedule

INTERVAL_MINUTES = 10


def create_scheduler(monitor: Monitor, db: Database) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone=timeutils.TZ)
    scheduler.add_job(
        monitor.run,
        trigger="interval",
        minutes=INTERVAL_MINUTES,
        next_run_time=datetime.now(timeutils.TZ),
        id="monitor",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=None,
    )
    scheduler.add_job(
        cleanup_old_data,
        trigger="cron",
        hour=3,
        minute=0,
        args=[db],
        next_run_time=datetime.now(timeutils.TZ),
        id="cleanup",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=None,
    )
    scheduler.add_job(
        ensure_two_months_schedule,
        trigger="cron",
        hour=3,
        minute=5,
        args=[db],
        id="autofill",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=None,
    )
    return scheduler
