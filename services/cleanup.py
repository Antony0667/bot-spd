import logging
from datetime import datetime, time, timedelta

import timeutils
from database import Database

logger = logging.getLogger(__name__)

KEEP_PAST_DAYS = 1
SENT_REMINDERS_KEEP = timedelta(days=7)


async def cleanup_old_data(db: Database, current: datetime | None = None) -> None:
    current = current or timeutils.now()
    trips_before = datetime.combine(current.date() - timedelta(days=KEEP_PAST_DAYS), time.min)
    trips_before = min(trips_before, current)
    trips, bookings, reminders = await db.delete_old_data(
        trips_before, current - SENT_REMINDERS_KEEP
    )
    logger.info(
        "Уборка: удалено рейсов %d, броней %d, отправленных напоминаний %d",
        trips, bookings, reminders,
    )
