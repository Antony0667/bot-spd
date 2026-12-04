import calendar
import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Belgrade")

DATETIME_FORMAT = "%H:%M %d.%m.%Y"
DATE_FORMAT = "%d.%m.%Y"
MONTHS_AHEAD = 2
MONTH_NAMES = (
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
)

_DATE_RE = re.compile(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4}")
_DATETIME_RE = re.compile(r"[0-9]{2}:[0-9]{2} [0-9]{2}\.[0-9]{2}\.[0-9]{4}")


def now() -> datetime:
    return datetime.now(TZ).replace(tzinfo=None, microsecond=0)


def to_iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def from_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


def format_datetime(value: datetime) -> str:
    return value.strftime(DATETIME_FORMAT)


def format_date(value: date) -> str:
    return value.strftime(DATE_FORMAT)


def format_month(year: int, month: int) -> str:
    return f"{MONTH_NAMES[month - 1]} {year}"


def parse_date(text: str) -> date | None:
    if not _DATE_RE.fullmatch(text):
        return None
    try:
        return datetime.strptime(text, DATE_FORMAT).date()
    except ValueError:
        return None


def parse_datetime(text: str) -> datetime | None:
    if not _DATETIME_RE.fullmatch(text):
        return None
    try:
        value = datetime.strptime(text, DATETIME_FORMAT)
    except ValueError:
        return None
    roundtrip = value.replace(tzinfo=TZ).astimezone(timezone.utc).astimezone(TZ)
    return value if roundtrip.replace(tzinfo=None) == value else None


def add_months(value: date, months: int) -> date:
    year, month = divmod(value.month - 1 + months, 12)
    year, month = value.year + year, month + 1
    return date(year, month, min(value.day, calendar.monthrange(year, month)[1]))


def last_booking_date(today: date) -> date:
    return add_months(today, MONTHS_AHEAD)


def is_within(trip: datetime, current: datetime, delta: timedelta) -> bool:
    left = (
        trip.replace(tzinfo=TZ).astimezone(timezone.utc)
        - current.replace(tzinfo=TZ).astimezone(timezone.utc)
    )
    return timedelta(0) < left <= delta
