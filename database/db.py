from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from enum import Enum, auto
from pathlib import Path

import aiosqlite

import timeutils
from .models import Booking, Schedule
from .schema import DEFAULT_PICKUP_ADDRESS, SCHEMA, VISA_REMINDERS_TABLE

_SCHEDULES_SQL = """
SELECT s.*, COALESCE(SUM(b.passengers_count), 0) AS booked_seats
FROM schedules s
LEFT JOIN bookings b ON b.schedule_id = s.id
{where}
GROUP BY s.id
ORDER BY s.trip_datetime
"""

_BOOKINGS_SQL = """
SELECT b.*, s.trip_datetime
FROM bookings b
JOIN schedules s ON s.id = b.schedule_id
{where}
ORDER BY s.trip_datetime, b.created_at, b.id
"""


class BookingResult(Enum):
    OK = auto()
    DUPLICATE = auto()
    NO_SEATS = auto()
    UNAVAILABLE = auto()
    LIMIT = auto()


def _schedule(row: aiosqlite.Row) -> Schedule:
    return Schedule(
        id=row["id"],
        trip_datetime=timeutils.from_iso(row["trip_datetime"]),
        cars_count=row["cars_count"],
        seats_per_car=row["seats_per_car"],
        total_seats=row["total_seats"],
        booked_seats=row["booked_seats"],
    )


def _booking(row: aiosqlite.Row) -> Booking:
    return Booking(
        id=row["id"],
        user_id=row["user_id"],
        username=row["username"],
        first_name=row["first_name"],
        phone=row["phone"],
        schedule_id=row["schedule_id"],
        passengers_count=row["passengers_count"],
        trip_datetime=timeutils.from_iso(row["trip_datetime"]),
    )


class Database:
    def __init__(self, path: Path | str) -> None:
        self.path = path

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        async with aiosqlite.connect(self.path, isolation_level=None) as conn:
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA foreign_keys = ON")
            yield conn

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        async with self._connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                await conn.rollback()
                raise
            await conn.commit()

    async def _fetch_all(self, sql: str, params: tuple = ()) -> list[aiosqlite.Row]:
        async with self._connect() as conn:
            return list(await conn.execute_fetchall(sql, params))

    async def init(self) -> None:
        async with self._connect() as conn:
            await conn.execute("PRAGMA journal_mode = WAL")
            await conn.executescript(SCHEMA)
            await conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES ('pickup_address', ?)",
                (DEFAULT_PICKUP_ADDRESS,),
            )
        await self._init_visa_reminders()

    async def _init_visa_reminders(self) -> None:
        async with self._transaction() as conn:
            columns = {
                row["name"]
                for row in await conn.execute_fetchall("PRAGMA table_info(visa_reminders)")
            }
            outdated = bool(columns) and "booking_id" not in columns
            if outdated:
                await conn.execute("ALTER TABLE visa_reminders RENAME TO visa_reminders_old")
            await conn.execute(VISA_REMINDERS_TABLE)
            if outdated:
                await conn.execute(
                    "INSERT INTO visa_reminders (user_id, remind_at, is_sent, updated_at) "
                    "SELECT user_id, remind_at, is_sent, updated_at FROM visa_reminders_old"
                )
                await conn.execute("DROP TABLE visa_reminders_old")

    async def get_pickup_address(self) -> str:
        rows = await self._fetch_all("SELECT value FROM settings WHERE key = 'pickup_address'")
        return rows[0]["value"] if rows else DEFAULT_PICKUP_ADDRESS

    async def set_pickup_address(self, address: str) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                "INSERT INTO settings (key, value) VALUES ('pickup_address', ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (address,),
            )

    async def upcoming_schedules(self, current: datetime) -> list[Schedule]:
        sql = _SCHEDULES_SQL.format(where="WHERE s.trip_datetime > ?")
        return [_schedule(r) for r in await self._fetch_all(sql, (timeutils.to_iso(current),))]

    async def get_schedule(self, schedule_id: int) -> Schedule | None:
        sql = _SCHEDULES_SQL.format(where="WHERE s.id = ?")
        rows = await self._fetch_all(sql, (schedule_id,))
        return _schedule(rows[0]) if rows else None

    async def find_schedule(self, trip: datetime) -> Schedule | None:
        sql = _SCHEDULES_SQL.format(where="WHERE s.trip_datetime = ?")
        rows = await self._fetch_all(sql, (timeutils.to_iso(trip),))
        return _schedule(rows[0]) if rows else None

    async def save_schedule(self, trip: datetime, cars: int, seats_per_car: int) -> int:
        async with self._transaction() as conn:
            rows = await conn.execute_fetchall(
                """
                INSERT INTO schedules (trip_datetime, cars_count, seats_per_car, total_seats)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (trip_datetime) DO UPDATE SET
                    cars_count    = excluded.cars_count,
                    seats_per_car = excluded.seats_per_car,
                    total_seats   = excluded.total_seats
                RETURNING id
                """,
                (timeutils.to_iso(trip), cars, seats_per_car, cars * seats_per_car),
            )
            schedule_id = list(rows)[0]["id"]
            await conn.execute(
                "DELETE FROM cancelled_trips WHERE trip_datetime = ?", (timeutils.to_iso(trip),)
            )
            return schedule_id

    async def delete_schedule(
        self, schedule_id: int, trip: datetime, current: datetime
    ) -> list[Booking] | None:
        trip_iso = timeutils.to_iso(trip)
        async with self._transaction() as conn:
            if trip <= current or not await conn.execute_fetchall(
                "SELECT 1 FROM schedules WHERE id = ? AND trip_datetime = ?",
                (schedule_id, trip_iso),
            ):
                return None
            sql = _BOOKINGS_SQL.format(where="WHERE b.schedule_id = ?")
            bookings = [_booking(r) for r in await conn.execute_fetchall(sql, (schedule_id,))]
            await conn.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
            await conn.execute(
                "INSERT OR IGNORE INTO cancelled_trips (trip_datetime) VALUES (?)", (trip_iso,)
            )
            return bookings

    async def add_trips_to_empty_days(
        self, trips: list[datetime], cars: int, seats_per_car: int
    ) -> int:
        async with self._transaction() as conn:
            busy = {
                row["day"]
                for row in await conn.execute_fetchall(
                    "SELECT substr(trip_datetime, 1, 10) AS day FROM schedules "
                    "UNION SELECT substr(trip_datetime, 1, 10) FROM cancelled_trips"
                )
            }
            rows = [
                (timeutils.to_iso(trip), cars, seats_per_car, cars * seats_per_car)
                for trip in trips
                if trip.date().isoformat() not in busy
            ]
            await conn.executemany(
                "INSERT INTO schedules (trip_datetime, cars_count, seats_per_car, total_seats) "
                "VALUES (?, ?, ?, ?)",
                rows,
            )
            return len(rows)

    async def sync_total_seats(self) -> int:
        async with self._transaction() as conn:
            cursor = await conn.execute(
                "UPDATE schedules SET total_seats = cars_count * seats_per_car "
                "WHERE total_seats != cars_count * seats_per_car"
            )
            return cursor.rowcount

    async def create_booking(
        self,
        *,
        user_id: int,
        username: str | None,
        first_name: str,
        phone: str,
        schedule_id: int,
        passengers: int,
        current: datetime,
        max_active: int | None = None,
        expected_trip: datetime | None = None,
    ) -> BookingResult:
        async with self._transaction() as conn:
            rows = list(await conn.execute_fetchall(
                "SELECT trip_datetime, cars_count * seats_per_car AS total "
                "FROM schedules WHERE id = ?",
                (schedule_id,),
            ))
            if not rows or rows[0]["trip_datetime"] <= timeutils.to_iso(current):
                return BookingResult.UNAVAILABLE
            if expected_trip and rows[0]["trip_datetime"] != timeutils.to_iso(expected_trip):
                return BookingResult.UNAVAILABLE

            if await conn.execute_fetchall(
                "SELECT 1 FROM bookings WHERE user_id = ? AND schedule_id = ?",
                (user_id, schedule_id),
            ):
                return BookingResult.DUPLICATE

            if max_active is not None:
                active = list(await conn.execute_fetchall(
                    "SELECT COUNT(*) AS n FROM bookings b "
                    "JOIN schedules s ON s.id = b.schedule_id "
                    "WHERE b.user_id = ? AND s.trip_datetime > ?",
                    (user_id, timeutils.to_iso(current)),
                ))[0]["n"]
                if active >= max_active:
                    return BookingResult.LIMIT

            booked = list(await conn.execute_fetchall(
                "SELECT COALESCE(SUM(passengers_count), 0) AS n "
                "FROM bookings WHERE schedule_id = ?",
                (schedule_id,),
            ))[0]["n"]
            if rows[0]["total"] - booked < passengers:
                return BookingResult.NO_SEATS

            await conn.execute(
                "INSERT INTO bookings (user_id, username, first_name, phone, "
                "schedule_id, passengers_count, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (user_id, username, first_name, phone, schedule_id, passengers,
                 timeutils.to_iso(current)),
            )
            return BookingResult.OK

    async def has_booking(self, user_id: int, schedule_id: int) -> bool:
        return bool(await self._fetch_all(
            "SELECT 1 FROM bookings WHERE user_id = ? AND schedule_id = ?",
            (user_id, schedule_id),
        ))

    async def user_bookings(self, user_id: int, current: datetime) -> list[Booking]:
        sql = _BOOKINGS_SQL.format(where="WHERE b.user_id = ? AND s.trip_datetime > ?")
        rows = await self._fetch_all(sql, (user_id, timeutils.to_iso(current)))
        return [_booking(r) for r in rows]

    async def schedule_bookings(self, schedule_id: int) -> list[Booking]:
        sql = _BOOKINGS_SQL.format(where="WHERE b.schedule_id = ?")
        return [_booking(r) for r in await self._fetch_all(sql, (schedule_id,))]

    async def latest_booking(self, user_id: int, trips_after: datetime) -> Booking | None:
        sql = _BOOKINGS_SQL.format(where="WHERE b.user_id = ? AND s.trip_datetime > ?")
        rows = await self._fetch_all(sql, (user_id, timeutils.to_iso(trips_after)))
        if not rows:
            return None
        return _booking(max(rows, key=lambda r: (r["created_at"], r["id"])))

    async def cancel_booking(
        self, booking_id: int, schedule_id: int, user_id: int, current: datetime
    ) -> tuple[Booking, bool] | None:
        async with self._transaction() as conn:
            sql = _BOOKINGS_SQL.format(
                where="WHERE b.id = ? AND b.schedule_id = ? AND b.user_id = ? "
                "AND s.trip_datetime > ?"
            )
            rows = list(await conn.execute_fetchall(
                sql, (booking_id, schedule_id, user_id, timeutils.to_iso(current))
            ))
            if not rows:
                return None
            reminder = await conn.execute(
                "DELETE FROM visa_reminders WHERE booking_id = ? AND is_sent = 0",
                (booking_id,),
            )
            had_reminder = reminder.rowcount > 0
            await conn.execute("DELETE FROM bookings WHERE id = ?", (booking_id,))
            return _booking(rows[0]), had_reminder

    async def unreminded_bookings(self, current: datetime) -> list[Booking]:
        sql = _BOOKINGS_SQL.format(where="WHERE b.reminded_24h = 0 AND s.trip_datetime > ?")
        return [_booking(r) for r in await self._fetch_all(sql, (timeutils.to_iso(current),))]

    async def mark_reminded(self, booking_id: int) -> None:
        async with self._transaction() as conn:
            await conn.execute("UPDATE bookings SET reminded_24h = 1 WHERE id = ?", (booking_id,))

    async def save_visa_reminder(
        self, booking_id: int, user_id: int, remind_at: datetime, current: datetime
    ) -> bool:
        async with self._transaction() as conn:
            cursor = await conn.execute(
                "INSERT INTO visa_reminders "
                "(user_id, booking_id, remind_at, is_sent, updated_at) "
                "SELECT user_id, id, ?, 0, ? FROM bookings WHERE id = ? AND user_id = ? "
                "ON CONFLICT (booking_id) DO UPDATE SET "
                "remind_at = excluded.remind_at, is_sent = 0, updated_at = excluded.updated_at",
                (timeutils.to_iso(remind_at), timeutils.to_iso(current), booking_id, user_id),
            )
            return cursor.rowcount == 1

    async def due_visa_reminders(self, current: datetime) -> list[tuple[int, int]]:
        rows = await self._fetch_all(
            "SELECT id, user_id FROM visa_reminders "
            "WHERE is_sent = 0 AND remind_at <= ? ORDER BY remind_at",
            (timeutils.to_iso(current),),
        )
        return [(r["id"], r["user_id"]) for r in rows]

    async def mark_visa_reminder_sent(self, reminder_id: int, current: datetime) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                "UPDATE visa_reminders SET is_sent = 1, updated_at = ? WHERE id = ?",
                (timeutils.to_iso(current), reminder_id),
            )

    async def delete_old_data(
        self, trips_before: datetime, reminders_sent_before: datetime
    ) -> tuple[int, int, int]:
        old_bookings = (
            "SELECT b.id FROM bookings b JOIN schedules s ON s.id = b.schedule_id "
            "WHERE s.trip_datetime < ?"
        )
        border = (timeutils.to_iso(trips_before),)
        async with self._transaction() as conn:
            await conn.execute(
                f"UPDATE visa_reminders SET booking_id = NULL WHERE booking_id IN ({old_bookings})",
                border,
            )
            reminders = await conn.execute(
                "DELETE FROM visa_reminders WHERE is_sent = 1 AND updated_at < ?",
                (timeutils.to_iso(reminders_sent_before),),
            )
            bookings = list(await conn.execute_fetchall(
                f"SELECT COUNT(*) AS n FROM ({old_bookings})", border
            ))[0]["n"]
            trips = await conn.execute("DELETE FROM schedules WHERE trip_datetime < ?", border)
            await conn.execute("DELETE FROM cancelled_trips WHERE trip_datetime < ?", border)
            return trips.rowcount, bookings, reminders.rowcount

    async def get_alert_signature(self, schedule_id: int) -> str | None:
        rows = await self._fetch_all(
            "SELECT signature FROM overbooking_alerts WHERE schedule_id = ?", (schedule_id,)
        )
        return rows[0]["signature"] if rows else None

    async def save_alert_signature(self, schedule_id: int, signature: str) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                "INSERT INTO overbooking_alerts (schedule_id, signature) VALUES (?, ?) "
                "ON CONFLICT (schedule_id) DO UPDATE SET signature = excluded.signature",
                (schedule_id, signature),
            )

    async def clear_overbooking(self, schedule_id: int) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                "DELETE FROM overbooking_alerts WHERE schedule_id = ?", (schedule_id,)
            )
            await conn.execute(
                "DELETE FROM overbooking_notices WHERE booking_id IN "
                "(SELECT id FROM bookings WHERE schedule_id = ?)",
                (schedule_id,),
            )

    async def claim_notice(self, booking_id: int) -> bool:
        async with self._transaction() as conn:
            cursor = await conn.execute(
                "INSERT OR IGNORE INTO overbooking_notices (booking_id) "
                "SELECT id FROM bookings WHERE id = ?",
                (booking_id,),
            )
            return cursor.rowcount == 1

    async def release_notice(self, booking_id: int) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                "DELETE FROM overbooking_notices WHERE booking_id = ?", (booking_id,)
            )
