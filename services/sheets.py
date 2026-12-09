import asyncio
import logging
from collections.abc import Awaitable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from typing import TypeVar

from aiogram import Bot
from google.oauth2.service_account import Credentials
from gspread.utils import ValueInputOption, ValueRenderOption, rowcol_to_a1
from gspread_asyncio import AsyncioGspreadClientManager

import texts
import timeutils
from config import Config
from database import Booking, Database, EditResult, SheetRow
from keyboards import book_kb
from . import sheet_format as fmt
from .monitor import Monitor
from .notifier import SendResult, client_line, notify_admins, safe_send, split_blocks

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
HTTP_TIMEOUT = 30
SYNC_TIMEOUT = 180
DEBOUNCE = 1.0
ALERT_AFTER_FAILURES = 3

T = TypeVar("T")


class SheetsError(Exception):
    pass


class _ClientManager(AsyncioGspreadClientManager):
    async def handle_gspread_error(self, e, method, args, kwargs):
        raise e

    async def handle_requests_error(self, e, method, args, kwargs):
        raise e


def create_manager(credentials_path: str) -> AsyncioGspreadClientManager:
    def credentials() -> Credentials:
        return Credentials.from_service_account_file(credentials_path, scopes=SCOPES)

    return _ClientManager(credentials)


async def _api(action: str, request: Awaitable[T]) -> T:
    try:
        return await request
    except Exception as error:
        detail = str(error) or str(error.__cause__ or "")
        raise SheetsError(f"{action}: {type(error).__name__} {detail}".strip()[:500]) from error


@dataclass
class SyncReport:
    error: str | None = None
    applied: int = 0
    schedule_rows: int = 0
    booking_rows: int = 0
    issues: list[str] = field(default_factory=list)


class SheetsSync:
    def __init__(
        self, bot: Bot, db: Database, config: Config, monitor: Monitor,
        manager: AsyncioGspreadClientManager | None = None,
    ) -> None:
        self.bot = bot
        self.db = db
        self.config = config
        self.monitor = monitor
        self.enabled = bool(config.google_sheet_id and config.google_credentials_path)
        self._manager = manager
        if self.enabled and manager is None:
            self._manager = create_manager(config.google_credentials_path)
        self._lock = asyncio.Lock()
        self._requested = asyncio.Event()
        self._worker: asyncio.Task | None = None
        self._failures = 0
        self._waiting: set[tuple[str, ...]] = set()

    def request(self) -> None:
        if self.enabled:
            self._requested.set()

    def start(self) -> None:
        if self.enabled:
            self._worker = asyncio.create_task(self._work())
        else:
            logger.warning(
                "Google Таблица не подключена: задайте GOOGLE_CREDENTIALS_PATH и GOOGLE_SHEET_ID"
            )

    async def stop(self) -> None:
        if self._worker:
            self._worker.cancel()
            with suppress(asyncio.CancelledError):
                await self._worker
            self._worker = None

    async def _work(self) -> None:
        while True:
            await self._requested.wait()
            await asyncio.sleep(DEBOUNCE)
            self._requested.clear()
            await self.sync()

    async def sync(self) -> SyncReport:
        report = SyncReport()
        if not self.enabled:
            report.error = texts.SHEETS_DISABLED
            return report
        async with self._lock:
            try:
                await asyncio.wait_for(self._sync(report), SYNC_TIMEOUT)
            except SheetsError as error:
                report.error = str(error)
                logger.error("Синхронизация с Google Таблицей не удалась: %s", error)
            except TimeoutError:
                report.error = "Google API не ответил вовремя"
                logger.error("Синхронизация с Google Таблицей: превышено время ожидания")
            except Exception as error:
                report.error = f"{type(error).__name__}: {error}"[:500]
                logger.exception("Ошибка синхронизации с Google Таблицей")
            try:
                await self._tell_admin(report)
            except Exception:
                logger.exception("Не удалось сообщить админу о синхронизации")
        return report

    async def _tell_admin(self, report: SyncReport) -> None:
        blocks = list(report.issues)
        if report.error:
            self._failures += 1
            if self._failures == ALERT_AFTER_FAILURES:
                blocks.append(texts.SHEETS_FAILING.format(error=report.error))
        else:
            self._failures = 0
        for message in split_blocks(blocks, "\n\n"):
            await notify_admins(self.bot, self.config.admin_ids, message)

    async def _sync(self, report: SyncReport) -> None:
        schedule_ws, bookings_ws = await self._open()
        errors = []
        for step, worksheet in (
            (self._pull_cancellations, bookings_ws),
            (self._sync_schedule, schedule_ws),
            (self._sync_bookings, bookings_ws),
        ):
            try:
                await step(worksheet, report)
            except SheetsError as error:
                errors.append(str(error))
        if errors:
            raise SheetsError("; ".join(dict.fromkeys(errors)))

    async def _open(self):
        client = await _api("Вход в Google", self._manager.authorize())
        http = getattr(getattr(client, "gc", None), "http_client", None)
        if http is not None:
            http.set_timeout(HTTP_TIMEOUT)
        spreadsheet = await _api(
            "Открытие таблицы", client.open_by_key(self.config.google_sheet_id)
        )
        sheets = await _api("Чтение списка листов", spreadsheet.worksheets())
        wanted = (
            ("Расписание и машины", fmt.SCHEDULE_HEADER),
            ("Записи пассажиров", fmt.BOOKINGS_HEADER),
        )
        if len(sheets) < len(wanted):
            for title, header in wanted[len(sheets):]:
                await _api(
                    f"Создание листа «{title}»",
                    spreadsheet.add_worksheet(title, rows=1000, cols=len(header)),
                )
            sheets = await _api("Чтение списка листов", spreadsheet.worksheets())
        return sheets[0], sheets[1]

    async def _read(self, worksheet, index: int, header: list[str]) -> list[list] | None:
        values = await _api(
            f"Чтение листа {index}",
            worksheet.get_values(value_render_option=ValueRenderOption.unformatted),
        )
        if all(fmt.is_blank(row) for row in values):
            await self._write_header(worksheet, index, header)
            return None
        first = fmt.row_cells(values[0], len(header))
        if header == fmt.BOOKINGS_HEADER and first == [*header[:-1], ""]:
            await self._write_header(worksheet, index, header)
        elif first != header:
            raise SheetsError(
                f"на листе {index} в первой строке не та шапка. Бот не трогает чужие данные: "
                f"очистите лист или верните шапку «{' | '.join(header)}»"
            )
        return values[1:]

    async def _write_header(self, worksheet, index: int, header: list[str]) -> None:
        missing = len(header) - worksheet.col_count
        if missing > 0:
            await _api(f"Расширение листа {index}", worksheet.add_cols(missing))
        await _api(
            f"Запись шапки листа {index}",
            worksheet.update([header], "A1", value_input_option=ValueInputOption.raw),
        )


    async def _sync_schedule(self, worksheet, report: SyncReport) -> None:
        values = await self._read(worksheet, 0, fmt.SCHEDULE_HEADER) or []
        sheet_id = self.config.google_sheet_id
        snapshot = await self.db.sheet_snapshot(sheet_id)
        pinned = {}
        if any(not fmt.is_blank(row) for row in values):
            pinned = await self._pull(values, snapshot, report)
        else:
            self._waiting.clear()

        trips = await self.db.upcoming_schedules(timeutils.now())
        width = len(fmt.SCHEDULE_HEADER)
        desired = _layout([fmt.schedule_row(t) for t in trips], pinned, width)
        await self._write_cells(worksheet, 0, values, desired, width)
        await self.db.save_sheet_snapshot(sheet_id, [fmt.snapshot_row(t) for t in trips])
        report.schedule_rows = len(trips)

    async def _pull(
        self, values: list[list], snapshot: list[SheetRow], report: SyncReport
    ) -> dict[int, list]:
        current = timeutils.now()
        parsed = fmt.parse_edits(values, snapshot)

        for base, name, value in parsed.invalid:
            if base.trip_datetime > current:
                report.issues.append(texts.SHEETS_BAD_VALUE.format(
                    dt=timeutils.format_datetime(base.trip_datetime),
                    field=texts.SHEETS_FIELDS[name], value=str(value)[:100],
                ))

        results = await self.db.apply_sheet_edits(parsed.edits, current)
        for result in results:
            self._describe(result, report)
        await self._apply_prices(values, current, report)
        await self._apply_addresses(values, current, report)
        waiting = await self._add_trips(parsed.unknown, bool(snapshot), current, report)
        if report.applied:
            try:
                await self.monitor.check_schedules()
            except Exception:
                logger.exception("Не удалось проверить расписание после правок из таблицы")
        width = len(fmt.SCHEDULE_HEADER)
        return {n: fmt.row_cells(values[n], width) for n in waiting}

    async def _apply_prices(
        self, values: list[list], current: datetime, report: SyncReport
    ) -> None:
        prices = fmt.parse_prices(values)
        upcoming = {t.trip_datetime for t in await self.db.upcoming_schedules(current)}
        for trip, value in prices.invalid.items():
            if trip in upcoming:
                report.issues.append(texts.SHEETS_BAD_VALUE.format(
                    dt=timeutils.format_datetime(trip),
                    field=texts.SHEETS_FIELDS["price"], value=str(value)[:100],
                ))
        for trip in prices.ambiguous:
            if trip in upcoming:
                report.issues.append(texts.SHEETS_PRICE_AMBIGUOUS.format(
                    dt=timeutils.format_datetime(trip)
                ))
        for trip in await self.db.apply_sheet_prices(prices.values, current):
            report.applied += 1
            logger.info(
                "Из таблицы: рейс %s, цена = %s",
                timeutils.format_datetime(trip), prices.values[trip],
            )

    async def _apply_addresses(
        self, values: list[list], current: datetime, report: SyncReport
    ) -> None:
        addresses = fmt.parse_addresses(values)
        upcoming = {t.trip_datetime for t in await self.db.upcoming_schedules(current)}
        for trip, value in addresses.invalid.items():
            if trip in upcoming:
                report.issues.append(texts.SHEETS_BAD_VALUE.format(
                    dt=timeutils.format_datetime(trip),
                    field=texts.SHEETS_FIELDS["address"], value=str(value)[:100],
                ))
        for trip in addresses.ambiguous:
            if trip in upcoming:
                report.issues.append(texts.SHEETS_ADDRESS_AMBIGUOUS.format(
                    dt=timeutils.format_datetime(trip)
                ))
        for trip in await self.db.apply_sheet_addresses(addresses.values, current):
            report.applied += 1
            logger.info(
                "Из таблицы: рейс %s, адрес = %r",
                timeutils.format_datetime(trip), addresses.values[trip],
            )

    async def _add_trips(
        self, rows: list[fmt.UnknownRow], known_sheet: bool, current: datetime,
        report: SyncReport,
    ) -> list[int]:
        waiting: dict[int, tuple[str, ...]] = {}
        for row in rows:
            if fmt.is_blank(row.cells[:5]):
                continue
            new, problem = fmt.parse_new_row(row.cells, current)
            if problem == "past" and not known_sheet:
                continue
            entered = tuple(str(v) for v in (*row.cells[:5], row.cells[6]))
            text = " | ".join(entered)
            existing = await self.db.find_schedule(new.trip) if new else None
            if existing:
                same = (new.address, new.price, new.cars, new.seats) == (
                    existing.address, existing.price, existing.cars_count,
                    max(existing.free_seats, 0),
                )
                if known_sheet and not same:
                    report.issues.append(texts.SHEETS_TRIP_EXISTS.format(row=text))
            elif row.ambiguous and problem != "incomplete":
                report.issues.append(texts.SHEETS_UNKNOWN_ROW.format(row=text))
            elif new:
                await self._create_trip(new, report)
            else:
                waiting[row.position] = entered
                if entered not in self._waiting:
                    report.issues.append(texts.SHEETS_ROW_WAITING.format(
                        reason=texts.SHEETS_ROW_PROBLEMS[problem], row=text
                    ))
        self._waiting = set(waiting.values())
        return list(waiting)

    async def _create_trip(self, new: fmt.NewTrip, report: SyncReport) -> None:
        if not await self.db.add_schedule(
            new.trip, new.cars, new.seats, new.price, new.address
        ):
            return
        report.applied += 1
        dt = timeutils.format_datetime(new.trip)
        logger.info("Из таблицы: создан рейс %s", dt)
        report.issues.append(texts.SHEETS_TRIP_CREATED.format(
            dt=dt, cars=new.cars, total=new.seats, price=new.price, address=new.address,
        ))

    def _describe(self, result: EditResult, report: SyncReport) -> None:
        base = result.edit.base
        dt = timeutils.format_datetime(base.trip_datetime)
        if result.status == "applied":
            report.applied += 1
            logger.info(
                "Из таблицы: рейс %s, %s = %r", dt, result.field,
                result.edit.changes[result.field],
            )
            changes = result.edit.changes
            if result.field == "cars" and changes["cars"] and "seats" not in changes:
                report.issues.append(texts.SHEETS_CARS_ONLY.format(
                    dt=dt, cars=changes["cars"], total=result.total
                ))
            if result.field == "trip" and result.bookings:
                lines = [f"{n}. {client_line(b)}" for n, b in enumerate(result.bookings, 1)]
                report.issues.append("\n".join([
                    texts.SHEETS_TRIP_MOVED.format(
                        old=dt,
                        new=timeutils.format_datetime(result.edit.changes["trip"]),
                    ),
                    *lines,
                ]))
            return
        template = {
            "conflict": texts.SHEETS_CONFLICT,
            "busy": texts.SHEETS_TIME_BUSY,
            "past": texts.SHEETS_TIME_PAST,
            "closed": texts.SHEETS_CLOSED_SEATS,
        }[result.status]
        report.issues.append(template.format(dt=dt, field=texts.SHEETS_FIELDS[result.field]))

    async def _write_cells(
        self, worksheet, index: int, values: list[list], desired: list[list], width: int
    ) -> None:
        updates = []
        for n in range(max(len(values), len(desired))):
            old = fmt.row_cells(values[n], width) if n < len(values) else [""] * width
            new = desired[n] if n < len(desired) else [""] * width
            column = 0
            while column < width:
                if _same(old[column], new[column]):
                    column += 1
                    continue
                end = column
                while end < width and not _same(old[end], new[end]):
                    end += 1
                updates.append({
                    "range": f"{rowcol_to_a1(n + 2, column + 1)}:{rowcol_to_a1(n + 2, end)}",
                    "values": [new[column:end]],
                })
                column = end
        if not updates:
            return
        missing = len(desired) + 1 - worksheet.row_count
        if missing > 0:
            await _api(f"Расширение листа {index}", worksheet.add_rows(missing))
        await _api(
            f"Обновление листа {index}",
            worksheet.batch_update(updates, value_input_option=ValueInputOption.raw),
        )


    async def _read_bookings(
        self, worksheet, current: datetime
    ) -> tuple[str, list[list], list[int | None], dict]:
        values = await self._read(worksheet, 1, fmt.BOOKINGS_HEADER)
        sheet_key = f"{self.config.google_sheet_id}:{worksheet.id}"
        if values is None:
            await self.db.save_sheet_bookings(sheet_key, {})
            values = []
        rows = [fmt.row_cells(raw, len(fmt.BOOKINGS_HEADER)) for raw in values]
        written = await self.db.sheet_bookings(sheet_key)
        bookings = await self.db.upcoming_bookings(datetime.min)
        owners = fmt.match_bookings(rows, bookings, written, current)
        return sheet_key, rows, owners, written

    async def _pull_cancellations(self, worksheet, report: SyncReport) -> None:
        current = timeutils.now()
        _, rows, owners, written = await self._read_bookings(worksheet, current)
        marked = {
            owner for row, owner in zip(rows, owners)
            if owner is not None and fmt.is_cancel_status(row)
        }
        deleted = written.keys() - set(owners)
        cancelled = 0
        for booking in await self.db.upcoming_bookings(current):
            if booking.id not in marked and booking.id not in deleted:
                continue
            reason = texts.SHEETS_REASON_STATUS if booking.id in marked \
                else texts.SHEETS_REASON_DELETED
            if await self._cancel_booking(booking, reason, current, report):
                cancelled += 1
        if cancelled:
            try:
                await self.monitor.check_schedules()
            except Exception:
                logger.exception("Не удалось проверить расписание после отмен из таблицы")

    async def _cancel_booking(
        self, booking: Booking, reason: str, current: datetime, report: SyncReport
    ) -> bool:
        if await self.db.cancel_booking(
            booking.id, booking.schedule_id, booking.user_id, current
        ) is None:
            return False
        logger.info("Из таблицы: отменена бронь %s (%s)", booking.id, reason)
        result = await safe_send(
            self.bot, booking.user_id,
            texts.SHEETS_BOOKING_CANCELLED_CLIENT.format(
                date=timeutils.format_date(booking.trip_datetime.date()),
                time=booking.trip_datetime.strftime("%H:%M"),
            ),
            reply_markup=book_kb(),
        )
        notice = texts.SHEETS_BOOKING_CANCELLED if result is SendResult.SENT \
            else texts.SHEETS_BOOKING_CANCELLED_UNSENT
        report.issues.append(notice.format(
            dt=timeutils.format_datetime(booking.trip_datetime),
            reason=reason, client=client_line(booking),
        ))
        return True

    async def _sync_bookings(self, worksheet, report: SyncReport) -> None:
        current = timeutils.now()
        sheet_key, rows, owners, written = await self._read_bookings(worksheet, current)
        trips = await self.db.upcoming_schedules(current)
        wanted = fmt.booking_rows(trips, await self.db.upcoming_bookings(current))
        marked = {
            owner for row, owner in zip(rows, owners)
            if owner in wanted and fmt.is_cancel_status(row)
        }

        kept: list[tuple[list, list]] = []
        stale: list[int] = []
        saved: dict[int, fmt.BookingKey] = {}
        bad_statuses = []
        for number, (row, owner) in enumerate(zip(rows, owners), 2):
            if owner in marked and fmt.is_cancel_status(row):
                wanted.pop(owner, None)
                kept.append((row, row))
                saved[owner] = fmt.booking_key(row)
            elif owner in wanted and owner not in marked:
                desired = wanted.pop(owner)
                status = str(row[fmt.STATUS_COLUMN]).strip()
                if status and status != fmt.STATUS_ACTIVE:
                    bad_statuses.append(texts.SHEETS_BAD_STATUS.format(
                        value=status[:100], row=" | ".join(str(v) for v in desired[:4])
                    ))
                kept.append((row, desired))
                saved[owner] = fmt.booking_key(desired)
            else:
                stale.append(number)

        added = {i: row for i, row in wanted.items() if i not in written}
        saved.update({i: written[i] for i in wanted if i in written})
        saved.update({i: fmt.booking_key(row) for i, row in added.items()})

        if stale:
            await self._delete_rows(worksheet, stale)
        if kept:
            await self._write_cells(
                worksheet, 1, [old for old, _ in kept], [new for _, new in kept],
                len(fmt.BOOKINGS_HEADER),
            )
        if added:
            await _api(
                "Добавление записей на лист 1",
                worksheet.append_rows(
                    list(added.values()),
                    value_input_option=ValueInputOption.raw,
                    table_range="A1",
                ),
            )
        await self.db.save_sheet_bookings(sheet_key, saved)
        report.issues.extend(bad_statuses)
        report.booking_rows = len(kept) + len(added)

    async def _delete_rows(self, worksheet, numbers: list[int]) -> None:
        if worksheet.row_count - len(numbers) < 2:
            await _api("Расширение листа 1", worksheet.add_rows(1))
        groups: list[list[int]] = []
        for number in numbers:
            if groups and number == groups[-1][1] + 1:
                groups[-1][1] = number
            else:
                groups.append([number, number])
        for first, last in reversed(groups):
            await _api("Удаление записей с листа 1", worksheet.delete_rows(first, last))


def _layout(rows: list[list], pinned: dict[int, list], width: int) -> list[list]:
    queue = iter(rows)
    size = max(len(rows) + len(pinned), max(pinned, default=-1) + 1)
    return [pinned[n] if n in pinned else next(queue, [""] * width) for n in range(size)]


def _same(old: object, new: object) -> bool:
    return type(old) is type(new) and old == new
