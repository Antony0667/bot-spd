import logging
from datetime import datetime, time, timedelta

import timeutils
from database import Database

logger = logging.getLogger(__name__)

DAYS_AHEAD = 60
STANDARD_TIMES = (time(8, 0), time(14, 0))
DEFAULT_CARS = 1
DEFAULT_TOTAL_SEATS = 8


async def ensure_two_months_schedule(db: Database, current: datetime | None = None) -> int:
    today = (current or timeutils.now()).date()
    days = [today + timedelta(days=offset) for offset in range(1, DAYS_AHEAD + 1)]
    trips = [datetime.combine(day, departure) for day in days for departure in STANDARD_TIMES]
    added = await db.add_trips_to_empty_days(trips, DEFAULT_CARS, DEFAULT_TOTAL_SEATS)
    logger.info(
        "Расписание проверено до %s: добавлено рейсов %d",
        timeutils.format_date(days[-1]), added,
    )
    return added
