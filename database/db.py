from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from enum import Enum, auto
from pathlib import Path

import aiosqlite

import timeutils
from .models import Booking, EditResult, Schedule, SheetEdit, SheetRow
from .schema import DEFAULT_PICKUP_ADDRESS, DEFAULT_PRICE, SCHEMA, VISA_REMINDERS_TABLE

_SCHEDULES_SQL = """
SELECT s.*, COALESCE(SUM(b.passengers_count), 0) AS booked_seats
FROM schedules s
LEFT JOIN bookings b ON b.schedule_id = s.id
{where}
GROUP BY s.id
ORDER BY s.trip_datetime
"""

_BOOKINGS_SQL = """
SELECT b.*, s.trip_datetime,
       s.pickup_address AS address,
       v.id IS NOT NULL AS has_reminder
FROM bookings b
JOIN schedules s ON s.id = b.schedule_id
LEFT JOIN visa_reminders v ON v.booking_id = b.id
{where}
ORDER BY s.trip_datetime, b.created_at, b.id
"""


class BookingResult(Enum):
    OK = auto()
    DUPLICATE = auto()
    NO_SEATS = auto()
    UNAVAILABLE = auto()
    LIMIT = auto()
    PRICE_CHANGED = auto()


def _schedule(row: aiosqlite.Row) -> Schedule:
    return Schedule(
        id=row["id"],
        trip_datetime=timeutils.from_iso(row["trip_datetime"]),
        cars_count=row["cars_count"],
        total_seats=row["total_seats"],
        booked_seats=row["booked_seats"],
        price=row["price"],
        address=row["pickup_address"] or DEFAULT_PICKUP_ADDRESS,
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
        price_per_seat=row["price_per_seat"],
        address=row["address"] or DEFAULT_PICKUP_ADDRESS,
        has_reminder=bool(row["has_reminder"]),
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
        await self._init_visa_reminders()
        await self._add_columns()
        await self._drop_seats_per_car()
        await self._unify_prices()
        await self._unify_addresses()

    async def _drop_seats_per_car(self) -> None:
        async with self._transaction() as conn:
            rows = await conn.execute_fetchall("PRAGMA table_info(schedules)")
            if "seats_per_car" in {row["name"] for row in rows}:
                await conn.execute(
                    "UPDATE schedules SET total_seats = cars_count * seats_per_car"
                )
                await conn.execute("ALTER TABLE schedules DROP COLUMN seats_per_car")

    async def _unify_prices(self) -> None:
        async with self._transaction() as conn:
            rows = list(await conn.execute_fetchall(
                "SELECT value FROM settings WHERE key = 'price'"
            ))
            price = int(rows[0]["value"]) if rows else DEFAULT_PRICE
            await conn.execute("UPDATE schedules SET price = ? WHERE price IS NULL", (price,))
            await conn.execute(
                "UPDATE bookings SET price_per_seat = ? WHERE price_per_seat IS NULL", (price,)
            )
            await conn.execute("DELETE FROM settings WHERE key = 'price'")
            columns = await conn.execute_fetchall("PRAGMA table_info(sheet_rows)")
            if "price_override" in {row["name"] for row in columns}:
                await conn.execute("ALTER TABLE sheet_rows DROP COLUMN price_override")

    async def _unify_addresses(self) -> None:
        async with self._transaction() as conn:
            rows = list(await conn.execute_fetchall(
                "SELECT value FROM settings WHERE key = 'pickup_address'"
            ))
            address = rows[0]["value"] if rows else DEFAULT_PICKUP_ADDRESS
            await conn.execute(
                "UPDATE schedules SET pickup_address = ? WHERE pickup_address IS NULL",
                (address,),
            )
            await conn.execute("DELETE FROM settings WHERE key = 'pickup_address'")
            columns = await conn.execute_fetchall("PRAGMA table_info(sheet_rows)")
            if "address_override" in {row["name"] for row in columns}:
                await conn.execute("ALTER TABLE sheet_rows DROP COLUMN address_override")

    async def _last_address(self, conn: aiosqlite.Connection) -> str:
        rows = list(await conn.execute_fetchall(
            "SELECT pickup_address FROM schedules WHERE pickup_address IS NOT NULL "
            "ORDER BY trip_datetime DESC LIMIT 1"
        ))
        return rows[0]["pickup_address"] if rows else DEFAULT_PICKUP_ADDRESS

    async def _add_columns(self) -> None:
        added = (
            ("schedules", "price", "INTEGER"),
            ("schedules", "pickup_address", "TEXT"),
            ("bookings", "price_per_seat", "INTEGER"),
            ("sheet_rows", "booked", "INTEGER"),
            ("sheet_rows", "total", "INTEGER"),
        )
        async with self._transaction() as conn:
            for table, column, kind in added:
                rows = await conn.execute_fetchall(f"PRAGMA table_info({table})")
                if column not in {row["name"] for row in rows}:
                    await conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")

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

    async def upcoming_bookings(self, current: datetime) -> list[Booking]:
        sql = _BOOKINGS_SQL.format(where="WHERE s.trip_datetime > ?")
        return [_booking(r) for r in await self._fetch_all(sql, (timeutils.to_iso(current),))]

    async def sheet_snapshot(self, sheet_id: str) -> list[SheetRow]:
        owner = await self._fetch_all("SELECT value FROM settings WHERE key = 'sheet_id'")
        if not owner or owner[0]["value"] != sheet_id:
            return []
        return [
            SheetRow(
                schedule_id=r["schedule_id"],
                trip_datetime=timeutils.from_iso(r["trip_datetime"]),
                price=r["price"],
                address=r["address"],
                cars=r["cars"],
                booked=r["booked"],
                total=r["total"],
            )
            for r in await self._fetch_all("SELECT * FROM sheet_rows ORDER BY position")
        ]

    async def save_sheet_snapshot(self, sheet_id: str, rows: list[SheetRow]) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                "INSERT INTO settings (key, value) VALUES ('sheet_id', ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (sheet_id,),
            )
            await conn.execute("DELETE FROM sheet_rows")
            await conn.executemany(
                "INSERT INTO sheet_rows (position, schedule_id, trip_datetime, price, "
                "address, cars, booked, total) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (n, r.schedule_id, timeutils.to_iso(r.trip_datetime), r.price,
                     r.address, r.cars, r.booked, r.total)
                    for n, r in enumerate(rows)
                ],
            )

    async def sheet_bookings(self, sheet_key: str) -> dict[int, tuple[str, str, str]]:
        rows = await self._fetch_all(
            "SELECT * FROM sheet_bookings WHERE sheet_key = ?", (sheet_key,)
        )
        return {r["booking_id"]: (r["trip_date"], r["trip_time"], r["user_id"]) for r in rows}

    async def save_sheet_bookings(
        self, sheet_key: str, rows: dict[int, tuple[str, str, str]]
    ) -> None:
        async with self._transaction() as conn:
            await conn.execute("DELETE FROM sheet_bookings")
            await conn.executemany(
                "INSERT INTO sheet_bookings (booking_id, sheet_key, trip_date, trip_time, "
                "user_id) SELECT id, ?, ?, ?, ? FROM bookings WHERE id = ?",
                [(sheet_key, *key, booking_id) for booking_id, key in rows.items()],
            )

    async def apply_sheet_edits(
        self, edits: list[SheetEdit], current: datetime
    ) -> list[EditResult]:
        results: list[EditResult] = []
        async with self._transaction() as conn:
            pending = list(edits)
            while pending:
                blocked = []
                for edit in pending:
                    outcome = await self._apply_sheet_edit(conn, edit, current)
                    if outcome is None:
                        blocked.append(edit)
                    else:
                        results.extend(outcome)
                if len(blocked) == len(pending):
                    results.extend(EditResult(e, "trip", "busy") for e in blocked)
                    break
                pending = blocked
        return results

    async def _apply_sheet_edit(
        self, conn: aiosqlite.Connection, edit: SheetEdit, current: datetime
    ) -> list[EditResult] | None:
        base, changes = edit.base, edit.changes
        rows = list(await conn.execute_fetchall(
            "SELECT * FROM schedules WHERE id = ?", (base.schedule_id,)
        ))
        if not rows:
            return []
        row = rows[0]
        trip = timeutils.from_iso(row["trip_datetime"])
        new_trip = changes.get("trip", base.trip_datetime)
        if trip not in (base.trip_datetime, new_trip) or trip <= current:
            return []

        results: list[EditResult] = []
        if new_trip != trip and "trip" in changes:
            if new_trip <= current:
                return [EditResult(edit, "trip", "past")]
            new_iso = timeutils.to_iso(new_trip)
            if await conn.execute_fetchall(
                "SELECT 1 FROM schedules WHERE trip_datetime = ?", (new_iso,)
            ):
                return None
            await self._move_trip(conn, base.schedule_id, trip, new_trip)
            sql = _BOOKINGS_SQL.format(where="WHERE b.schedule_id = ?")
            bookings = tuple(
                _booking(r) for r in await conn.execute_fetchall(sql, (base.schedule_id,))
            )
            results.append(EditResult(edit, "trip", "applied", bookings))

        results.extend(await self._apply_capacity(conn, edit, row))
        return results

    async def apply_sheet_prices(
        self, prices: dict[datetime, int], current: datetime
    ) -> list[datetime]:
        changed = []
        async with self._transaction() as conn:
            for trip, price in prices.items():
                cursor = await conn.execute(
                    "UPDATE schedules SET price = ? "
                    "WHERE trip_datetime = ? AND trip_datetime > ? AND price != ?",
                    (price, timeutils.to_iso(trip), timeutils.to_iso(current), price),
                )
                if cursor.rowcount:
                    changed.append(trip)
        return changed

    async def apply_sheet_addresses(
        self, addresses: dict[datetime, str], current: datetime
    ) -> list[datetime]:
        changed = []
        async with self._transaction() as conn:
            for trip, address in addresses.items():
                cursor = await conn.execute(
                    "UPDATE schedules SET pickup_address = ? "
                    "WHERE trip_datetime = ? AND trip_datetime > ? "
                    "AND pickup_address IS NOT ?",
                    (address, timeutils.to_iso(trip), timeutils.to_iso(current), address),
                )
                if cursor.rowcount:
                    changed.append(trip)
        return changed

    async def _apply_capacity(
        self, conn: aiosqlite.Connection, edit: SheetEdit, row: aiosqlite.Row
    ) -> list[EditResult]:
        base, changes = edit.base, edit.changes
        results: list[EditResult] = []
        cars, total = row["cars_count"], row["total_seats"]
        if "cars" in changes and changes["cars"] != cars:
            if cars != base.cars:
                results.append(EditResult(edit, "cars", "conflict"))
            else:
                cars = changes["cars"]
                if cars and not row["cars_count"]:
                    total = list(await conn.execute_fetchall(
                        "SELECT COALESCE(SUM(passengers_count), 0) AS n "
                        "FROM bookings WHERE schedule_id = ?",
                        (base.schedule_id,),
                    ))[0]["n"]
        if not cars:
            total = 0

        if "seats" in changes:
            booked, free = changes["seats"]
            wanted = booked + free
            if not cars:
                if free:
                    results.append(EditResult(edit, "seats", "closed"))
            elif wanted != row["total_seats"]:
                if row["total_seats"] != base.total:
                    results.append(EditResult(edit, "seats", "conflict"))
                else:
                    total = wanted
                    results.append(EditResult(edit, "seats", "applied", total=total))
            else:
                total = wanted

        if cars != row["cars_count"]:
            results.append(EditResult(edit, "cars", "applied", total=total))
        if (cars, total) != (row["cars_count"], row["total_seats"]):
            await conn.execute(
                "UPDATE schedules SET cars_count = ?, total_seats = ? WHERE id = ?",
                (cars, total, base.schedule_id),
            )
        return results

    async def _move_trip(
        self, conn: aiosqlite.Connection, schedule_id: int, old: datetime, new: datetime
    ) -> None:
        new_iso = timeutils.to_iso(new)
        await conn.execute(
            "UPDATE schedules SET trip_datetime = ? WHERE id = ?", (new_iso, schedule_id)
        )
        await conn.execute("DELETE FROM cancelled_trips WHERE trip_datetime = ?", (new_iso,))
        await conn.execute(
            "UPDATE bookings SET reminded_24h = 0 WHERE schedule_id = ?", (schedule_id,)
        )
        reminders = await conn.execute_fetchall(
            "SELECT v.id, v.remind_at FROM visa_reminders v "
            "JOIN bookings b ON b.id = v.booking_id "
            "WHERE b.schedule_id = ? AND v.is_sent = 0",
            (schedule_id,),
        )
        await conn.executemany(
            "UPDATE visa_reminders SET remind_at = ? WHERE id = ?",
            [
                (timeutils.to_iso(timeutils.from_iso(r["remind_at"]) + (new - old)), r["id"])
                for r in reminders
            ],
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

    async def save_schedule(self, trip: datetime, cars: int, total_seats: int) -> int:
        async with self._transaction() as conn:
            rows = await conn.execute_fetchall(
                """
                INSERT INTO schedules
                    (trip_datetime, cars_count, total_seats, price, pickup_address)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (trip_datetime) DO UPDATE SET
                    cars_count  = excluded.cars_count,
                    total_seats = excluded.total_seats
                RETURNING id
                """,
                (timeutils.to_iso(trip), cars, total_seats if cars else 0, DEFAULT_PRICE,
                 await self._last_address(conn)),
            )
            schedule_id = list(rows)[0]["id"]
            await conn.execute(
                "DELETE FROM cancelled_trips WHERE trip_datetime = ?", (timeutils.to_iso(trip),)
            )
            return schedule_id

    async def add_schedule(
        self, trip: datetime, cars: int, total_seats: int, price: int, address: str
    ) -> bool:
        trip_iso = timeutils.to_iso(trip)
        async with self._transaction() as conn:
            cursor = await conn.execute(
                "INSERT INTO schedules (trip_datetime, cars_count, total_seats, "
                "price, pickup_address) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (trip_datetime) DO NOTHING",
                (trip_iso, cars, total_seats, price, address),
            )
            if cursor.rowcount != 1:
                return False
            await conn.execute("DELETE FROM cancelled_trips WHERE trip_datetime = ?", (trip_iso,))
            return True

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
        self, trips: list[datetime], cars: int, total_seats: int
    ) -> int:
        async with self._transaction() as conn:
            busy = {
                row["day"]
                for row in await conn.execute_fetchall(
                    "SELECT substr(trip_datetime, 1, 10) AS day FROM schedules "
                    "UNION SELECT substr(trip_datetime, 1, 10) FROM cancelled_trips"
                )
            }
            address = await self._last_address(conn)
            rows = [
                (timeutils.to_iso(trip), cars, total_seats, DEFAULT_PRICE, address)
                for trip in trips
                if trip.date().isoformat() not in busy
            ]
            await conn.executemany(
                "INSERT INTO schedules (trip_datetime, cars_count, total_seats, price, "
                "pickup_address) VALUES (?, ?, ?, ?, ?)",
                rows,
            )
            return len(rows)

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
        expected_price: int | None = None,
    ) -> BookingResult:
        async with self._transaction() as conn:
            rows = list(await conn.execute_fetchall(
                "SELECT trip_datetime, total_seats AS total, price "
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

            price = rows[0]["price"]
            if expected_price is not None and price != expected_price:
                return BookingResult.PRICE_CHANGED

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
                "schedule_id, passengers_count, created_at, price_per_seat) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (user_id, username, first_name, phone, schedule_id, passengers,
                 timeutils.to_iso(current), price),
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
