"""Содержимое листов Google Таблицы и разбор правок админа. Без обращений к Google API."""

import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import timeutils
from database import Booking, Schedule, SheetEdit, SheetRow
from limits import MAX_ADDRESS, MAX_CARS, MAX_PRICE, VISA_REMINDER_DELAY

SCHEDULE_HEADER = [
    "Дата", "Время отправления", "Адрес сбора", "Цена за место", "Кол-во машин",
    "Занято мест", "Свободно мест",
]
BOOKINGS_HEADER = [
    "Дата поездки", "Время", "№ машины (или слот)", "Кол-во мест", "Итоговая сумма",
    "Имя клиента", "@username", "Telegram ID", "Напоминание (20 дн.)",
]

_SHEETS_EPOCH = date(1899, 12, 30)
_INVALID = object()


def cell(value: object) -> object:
    """Приводит значение из API к виду, пригодному для сравнения."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def row_cells(row: list, width: int) -> list:
    return [cell(row[i]) if i < len(row) else "" for i in range(width)]


def is_blank(row: list) -> bool:
    return all(cell(v) == "" for v in row)


def schedule_row(trip: Schedule) -> list:
    return [
        timeutils.format_date(trip.trip_datetime.date()),
        trip.trip_datetime.strftime("%H:%M"),
        trip.address,
        trip.price,
        trip.cars_count,
        trip.booked_seats,
        max(trip.free_seats, 0),
    ]


def snapshot_row(trip: Schedule) -> SheetRow:
    return SheetRow(
        schedule_id=trip.id,
        trip_datetime=trip.trip_datetime,
        price=trip.price,
        price_override=trip.price_override,
        address=trip.address,
        address_override=trip.address_override,
        cars=trip.cars_count,
    )


def car_labels(bookings: list[Booking], trip: Schedule) -> dict[int, str | int]:
    """Рассадка по машинам в порядке записи; кому не хватило мест — «нет места»."""
    labels: dict[int, str | int] = {}
    taken = 0
    for booking in bookings:
        if taken + booking.passengers_count > trip.total_seats:
            labels[booking.id] = "нет места"
            continue
        first = taken // trip.seats_per_car + 1
        taken += booking.passengers_count
        last = (taken - 1) // trip.seats_per_car + 1
        labels[booking.id] = first if first == last else f"{first}-{last}"
    return labels


def booking_rows(trips: list[Schedule], bookings: list[Booking]) -> list[list]:
    rows = []
    for trip in trips:
        own = sorted(
            (b for b in bookings if b.schedule_id == trip.id), key=lambda b: b.id
        )
        labels = car_labels(own, trip)
        for b in own:
            remind_at = timeutils.format_datetime(b.trip_datetime + VISA_REMINDER_DELAY)
            state = "включено" if b.has_reminder else "не включено"
            rows.append([
                timeutils.format_date(b.trip_datetime.date()),
                b.trip_datetime.strftime("%H:%M"),
                labels[b.id],
                b.passengers_count,
                b.total_price,
                b.first_name,
                f"@{b.username}" if b.username else "-",
                b.user_id,
                f"{remind_at} ({state})",
            ])
    return rows


def booking_key(row: list) -> tuple[str, str, str]:
    return str(row[0]), str(row[1]), str(row[7])


def parse_date_cell(value: object) -> str | None:
    value = cell(value)
    if isinstance(value, int) and not isinstance(value, bool):
        if not 30_000 <= value <= 80_000:
            return None
        return timeutils.format_date(_SHEETS_EPOCH + timedelta(days=value))
    text = str(value).strip()
    for pattern in (timeutils.DATE_FORMAT, "%Y-%m-%d"):
        try:
            return timeutils.format_date(datetime.strptime(text, pattern).date())
        except ValueError:
            pass
    return None


def parse_time_cell(value: object) -> str | None:
    value = cell(value)
    if isinstance(value, float) and 0 <= value < 1:
        minutes = round(value * 24 * 60)
        if minutes >= 24 * 60:
            return None
        return f"{minutes // 60:02d}:{minutes % 60:02d}"
    if isinstance(value, int) and value == 0:
        return "00:00"
    match = re.fullmatch(r"([0-9]{1,2}):([0-9]{2})(?::00)?", str(value).strip())
    if not match or int(match[1]) > 23 or int(match[2]) > 59:
        return None
    return f"{int(match[1]):02d}:{match[2]}"


def _parse_int(value: object, low: int, high: int) -> object:
    value = cell(value)
    if isinstance(value, str):
        text = re.sub(r"\s", "", value).lower()
        text = re.sub(r"(динар(ов|а)?|дин\.?|rsd)$", "", text)
        if not re.fullmatch(r"[0-9]{1,9}", text):
            return _INVALID
        value = int(text)
    if type(value) is not int or not low <= value <= high:
        return _INVALID
    return value


@dataclass
class Parsed:
    edits: list[SheetEdit]
    invalid: list[tuple[SheetRow, str, object]]  # строка, поле, введённое значение
    unknown: list[list]


def _editable(row: list) -> tuple:
    """Дата, время, адрес, цена и машины — всё, что админ может менять."""
    return tuple(str(v) for v in row[:5])


def _shown(base: SheetRow) -> list:
    return [
        timeutils.format_date(base.trip_datetime.date()),
        base.trip_datetime.strftime("%H:%M"),
        base.address,
        base.price,
        base.cars,
    ]


def _match(rows: list[list], snapshot: list[SheetRow]) -> tuple[list, list[list]]:
    """Сопоставляет строки листа с тем, что бот записал в прошлый раз.

    Столбца с ID нет, поэтому: если даты стоят на прежних местах, строки сверяются по
    порядку; если строки сортировали, добавляли или удаляли — по дате и времени, а
    изменённое время узнаётся, только когда на эту дату осталась ровно одна пара.
    """
    shown = [_shown(base) for base in snapshot]
    dates = [parse_date_cell(row[0]) for row in rows]
    if len(rows) == len(snapshot) and all(d == s[0] for d, s in zip(dates, shown)):
        return list(zip(rows, snapshot)), []

    free = {(s[0], s[1]): i for i, s in enumerate(shown)}
    pairs, rest = [], []
    for row, day in zip(rows, dates):
        index = free.pop((day, parse_time_cell(row[1])), None)
        if index is None:
            rest.append((row, day))
        else:
            pairs.append((row, snapshot[index]))

    spare = Counter(day for day, _ in free)
    extra = Counter(day for _, day in rest)
    unknown = []
    for row, day in rest:
        if spare[day] == 1 and extra[day] == 1:
            index = next(i for key, i in free.items() if key[0] == day)
            pairs.append((row, snapshot[index]))
        else:
            unknown.append(row)
    return pairs, unknown


def parse_edits(values: list[list], snapshot: list[SheetRow]) -> Parsed:
    """values — строки листа расписания без шапки."""
    rows = [row_cells(r, len(SCHEDULE_HEADER)) for r in values]
    rows = [r for r in rows if not is_blank(r)]
    result = Parsed([], [], [])
    # Простая сортировка строк — не правка.
    if Counter(map(_editable, rows)) == Counter(_editable(_shown(b)) for b in snapshot):
        return result

    pairs, result.unknown = _match(rows, snapshot)
    for row, base in pairs:
        was = _shown(base)
        changes: dict = {}

        if str(row[1]) != was[1]:
            time = parse_time_cell(row[1])
            trip = timeutils.parse_datetime(f"{time} {was[0]}") if time else None
            if trip is None:
                result.invalid.append((base, "trip", row[1]))
            elif trip != base.trip_datetime:
                changes["trip"] = trip

        if str(row[2]) != was[2]:
            address = str(row[2]).strip()
            if len(address) > MAX_ADDRESS:
                result.invalid.append((base, "address", row[2]))
            elif address != base.address:
                changes["address"] = address or None

        if str(row[3]) != str(was[3]):
            price = None if str(row[3]).strip() == "" else _parse_int(row[3], 1, MAX_PRICE)
            if price is _INVALID:
                result.invalid.append((base, "price", row[3]))
            elif price != base.price:
                changes["price"] = price

        if str(row[4]) != str(was[4]):
            cars = _parse_int(row[4], 0, MAX_CARS)
            if cars is _INVALID:
                result.invalid.append((base, "cars", row[4]))
            elif cars != base.cars:
                changes["cars"] = cars

        if changes:
            result.edits.append(SheetEdit(base, changes))
    return result
