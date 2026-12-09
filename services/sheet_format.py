import re
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import accumulate

import timeutils
from database import Booking, Schedule, SheetEdit, SheetRow
from limits import (
    MAX_ADDRESS, MAX_CARS, MAX_PRICE, MAX_TOTAL_SEATS, VISA_REMINDER_DELAY,
)

SCHEDULE_HEADER = [
    "Дата", "Время отправления", "Адрес сбора", "Цена за место", "Кол-во машин",
    "Занято мест", "Свободно мест",
]
BOOKINGS_HEADER = [
    "Дата поездки", "Время", "№ машины (или слот)", "Кол-во мест", "Итоговая сумма",
    "Имя клиента", "@username", "Telegram ID", "Напоминание (20 дн.)", "Статус",
]
STATUS_COLUMN = BOOKINGS_HEADER.index("Статус")
STATUS_ACTIVE = "Активна"
CANCEL_STATUSES = {"отмена", "отменить", "отменена"}

_SHEETS_EPOCH = date(1899, 12, 30)
_INVALID = object()


def cell(value: object) -> object:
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
        address=trip.address,
        cars=trip.cars_count,
        booked=trip.booked_seats,
        total=trip.total_seats,
    )


def car_labels(bookings: list[Booking], trip: Schedule) -> dict[int, str | int]:
    labels: dict[int, str | int] = {}
    cars = max(trip.cars_count, 1)
    size, extra = divmod(trip.total_seats, cars)
    ends = list(accumulate(size + (n < extra) for n in range(cars)))
    taken = 0
    for booking in bookings:
        if taken + booking.passengers_count > trip.total_seats:
            labels[booking.id] = "нет места"
            continue
        first = bisect_right(ends, taken) + 1
        taken += booking.passengers_count
        last = bisect_right(ends, taken - 1) + 1
        labels[booking.id] = first if first == last else f"{first}-{last}"
    return labels


def booking_rows(trips: list[Schedule], bookings: list[Booking]) -> dict[int, list]:
    rows = {}
    for trip in trips:
        own = sorted(
            (b for b in bookings if b.schedule_id == trip.id), key=lambda b: b.id
        )
        labels = car_labels(own, trip)
        for b in own:
            remind_at = timeutils.format_datetime(b.trip_datetime + VISA_REMINDER_DELAY)
            state = "включено" if b.has_reminder else "не включено"
            rows[b.id] = [
                timeutils.format_date(b.trip_datetime.date()),
                b.trip_datetime.strftime("%H:%M"),
                labels[b.id],
                b.passengers_count,
                b.total_price,
                b.first_name,
                f"@{b.username}" if b.username else "-",
                b.user_id,
                f"{remind_at} ({state})",
                STATUS_ACTIVE,
            ]
    return rows


BookingKey = tuple[str, str, str]


def booking_key(row: list) -> BookingKey:
    return (
        parse_date_cell(row[0]) or str(cell(row[0])).strip(),
        parse_time_cell(row[1]) or str(cell(row[1])).strip(),
        str(cell(row[7])).strip(),
    )


def current_key(booking: Booking) -> BookingKey:
    return (
        timeutils.format_date(booking.trip_datetime.date()),
        booking.trip_datetime.strftime("%H:%M"),
        str(booking.user_id),
    )


def is_cancel_status(row: list) -> bool:
    return str(row[STATUS_COLUMN]).strip().lower() in CANCEL_STATUSES


def _similarity(first: BookingKey, second: BookingKey) -> int:
    date_same, time_same, user_same = (a == b for a, b in zip(first, second))
    if not (user_same or (date_same and time_same)):
        return 0
    return date_same + time_same + user_same


def match_bookings(
    rows: list[list], bookings: list[Booking], written: dict[int, BookingKey],
    current: datetime,
) -> list[int | None]:
    lookup = {current_key(b): b.id for b in bookings}
    lookup.update({key: booking_id for booking_id, key in written.items()})
    owners = [lookup.get(booking_key(row)) for row in rows]

    found = set(owners)
    missing = [b for b in bookings if b.id not in found and b.trip_datetime > current]
    candidates = []
    for index, row in enumerate(rows):
        if owners[index] is not None or is_blank(row) or is_cancel_status(row):
            continue
        key = booking_key(row)
        for b in missing:
            known = [current_key(b), written.get(b.id)]
            score = max(_similarity(key, k) for k in known if k)
            if score:
                candidates.append((-score, index, b.id))
    for _, index, booking_id in sorted(candidates):
        if owners[index] is None and booking_id not in found:
            owners[index] = booking_id
            found.add(booking_id)
    return owners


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


def schedule_cells(row: list) -> list:
    cells = row_cells(row, len(SCHEDULE_HEADER))
    cells[0] = parse_date_cell(cells[0]) or cells[0]
    cells[1] = parse_time_cell(cells[1]) or cells[1]
    return cells


@dataclass(frozen=True)
class NewTrip:
    trip: datetime
    address: str
    price: int
    cars: int
    seats: int


def parse_new_row(row: list, current: datetime) -> tuple[NewTrip | None, str | None]:
    if any(str(v).strip() == "" for v in (*row[:5], row[6])):
        return None, "incomplete"
    day, time = parse_date_cell(row[0]), parse_time_cell(row[1])
    if day is None:
        return None, "date"
    trip = timeutils.parse_datetime(f"{time} {day}") if time else None
    if trip is None:
        return None, "time"
    if trip <= current:
        return None, "past"
    address = str(row[2]).strip()
    if len(address) > MAX_ADDRESS:
        return None, "address"
    price = _parse_int(row[3], 1, MAX_PRICE)
    if price is _INVALID:
        return None, "price"
    cars = _parse_int(row[4], 1, MAX_CARS)
    if cars is _INVALID:
        return None, "cars"
    seats = _parse_int(row[6], 1, MAX_TOTAL_SEATS)
    if seats is _INVALID:
        return None, "seats"
    return NewTrip(trip, address, price, cars, seats), None


@dataclass(frozen=True)
class UnknownRow:
    position: int
    cells: list
    ambiguous: bool


@dataclass
class Parsed:
    edits: list[SheetEdit]
    invalid: list[tuple[SheetRow, str, object]]
    unknown: list[UnknownRow]


def _editable(row: list) -> tuple:
    return tuple(str(v) for v in (*row[:2], row[4], row[6]))


def _shown(base: SheetRow) -> list:
    return [
        timeutils.format_date(base.trip_datetime.date()),
        base.trip_datetime.strftime("%H:%M"),
        base.address,
        base.price,
        base.cars,
        base.booked,
        base.free,
    ]


def _match(
    rows: list[list], snapshot: list[SheetRow]
) -> tuple[list, list[tuple[list, bool]]]:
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
            unknown.append((row, spare[day] > 0))
    return pairs, unknown


def _slot(row: list) -> tuple[str | None, str | None]:
    return parse_date_cell(row[0]), parse_time_cell(row[1])


def _split_typed(rows: list[list], snapshot: list[SheetRow]) -> tuple[list[list], list[list]]:
    known = {_slot(_shown(base)) for base in snapshot}
    taken = {_slot(r) for r in rows if not is_blank(r[5:6])}
    written, typed = [], []
    for row in rows:
        new = is_blank(row[5:6]) and (_slot(row) not in known or _slot(row) in taken)
        (typed if new else written).append(row)
    return written, typed


@dataclass
class Prices:
    values: dict[datetime, int]
    invalid: dict[datetime, object]
    ambiguous: list[datetime]


def parse_prices(values: list[list]) -> Prices:
    trips: dict[datetime, list[list]] = {}
    for raw in values:
        row = schedule_cells(raw)
        day, time = _slot(row)
        trip = timeutils.parse_datetime(f"{time} {day}") if day and time else None
        if trip:
            trips.setdefault(trip, []).append(row)

    result = Prices({}, {}, [])
    for trip, rows in trips.items():
        written = [r for r in rows if not is_blank(r[5:6])]
        entered = [r[3] for r in written or rows if str(r[3]).strip()]
        found = set()
        for value in entered:
            price = _parse_int(value, 1, MAX_PRICE)
            if price is _INVALID:
                result.invalid[trip] = value
            else:
                found.add(price)
        if len(found) == 1:
            result.values[trip] = found.pop()
        elif found:
            result.ambiguous.append(trip)
    return result


@dataclass
class Addresses:
    values: dict[datetime, str]
    invalid: dict[datetime, object]
    ambiguous: list[datetime]


def parse_addresses(values: list[list]) -> Addresses:
    trips: dict[datetime, list[list]] = {}
    for raw in values:
        row = schedule_cells(raw)
        day, time = _slot(row)
        trip = timeutils.parse_datetime(f"{time} {day}") if day and time else None
        if trip:
            trips.setdefault(trip, []).append(row)

    result = Addresses({}, {}, [])
    for trip, rows in trips.items():
        written = [r for r in rows if not is_blank(r[5:6])]
        entered = [r[2] for r in written or rows if str(r[2]).strip()]
        found = set()
        for value in entered:
            address = str(value).strip()
            if len(address) > MAX_ADDRESS:
                result.invalid[trip] = value
            else:
                found.add(address)
        if len(found) == 1:
            result.values[trip] = found.pop()
        elif found:
            result.ambiguous.append(trip)
    return result


def parse_edits(values: list[list], snapshot: list[SheetRow]) -> Parsed:
    numbered = [(n, schedule_cells(r)) for n, r in enumerate(values)]
    numbered = [(n, r) for n, r in numbered if not is_blank(r)]
    positions = {id(r): n for n, r in numbered}
    rows = [r for _, r in numbered]
    result = Parsed([], [], [])
    if Counter(map(_editable, rows)) == Counter(_editable(_shown(b)) for b in snapshot):
        return result

    written, typed = _split_typed(rows, snapshot)
    pairs, unknown = _match(written, snapshot)
    unknown += [(r, False) for r in typed]
    result.unknown = [UnknownRow(positions[id(r)], r, ambiguous) for r, ambiguous in unknown]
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

        if str(row[4]) != str(was[4]):
            cars = _parse_int(row[4], 0, MAX_CARS)
            if cars is _INVALID:
                result.invalid.append((base, "cars", row[4]))
            elif cars != base.cars:
                changes["cars"] = cars

        if base.free is not None and str(row[6]).strip() and str(row[6]) != str(base.free):
            seats = _parse_int(row[6], 0, MAX_TOTAL_SEATS)
            if seats is _INVALID:
                result.invalid.append((base, "seats", row[6]))
            elif seats != base.free:
                booked = _parse_int(row[5], 0, MAX_TOTAL_SEATS)
                changes["seats"] = (base.booked if booked is _INVALID else booked, seats)

        if changes:
            result.edits.append(SheetEdit(base, changes))
    return result
