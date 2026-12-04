import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from aiogram import Bot

import texts
import timeutils
from config import Config
from database import Booking, Database, Schedule
from keyboards import admin_chat_kb, book_kb, notify_kb, trip_stamp
from .notifier import SendResult, client_line, safe_send, split_blocks

logger = logging.getLogger(__name__)

REMIND_BEFORE = timedelta(hours=24)


def overbooked_bookings(trip: Schedule, bookings: list[Booking]) -> list[Booking]:
    left = trip.total_seats
    affected = []
    for booking in bookings:
        if booking.passengers_count <= left:
            left -= booking.passengers_count
        else:
            affected.append(booking)
    return affected


def alert_signature(trip: Schedule, affected: list[Booking]) -> str:
    return f"{trip.total_seats}:" + ",".join(str(b.id) for b in affected)


@dataclass
class DeleteReport:
    sent: int
    failed: list[Booking]


@dataclass
class NotifyReport:
    trip: Schedule
    sent: int
    skipped: int
    failed: list[Booking]


class Monitor:
    def __init__(self, bot: Bot, db: Database, config: Config) -> None:
        self.bot = bot
        self.db = db
        self.config = config
        self._lock = asyncio.Lock()

    async def run(self) -> None:
        steps = (self.check_schedules, self.send_reminders, self.send_visa_reminders)
        for step in steps:
            try:
                await step()
            except Exception:
                logger.exception("Ошибка в фоновой задаче %s", step.__name__)

    async def check_schedules(self) -> None:
        async with self._lock:
            fixed = await self.db.sync_total_seats()
            if fixed:
                logger.info("Пересчитано total_seats у рейсов: %d", fixed)
            trips = await self.db.upcoming_schedules(timeutils.now())
            logger.info(
                "Проверка расписания: рейсов %d, свободных мест %d",
                len(trips), sum(max(t.free_seats, 0) for t in trips),
            )
            for trip in trips:
                try:
                    await self._check_trip(trip)
                except Exception:
                    logger.exception("Не удалось проверить рейс %s", trip.id)

    async def _check_trip(self, trip: Schedule) -> None:
        if trip.free_seats >= 0:
            await self.db.clear_overbooking(trip.id)
            return

        affected = overbooked_bookings(trip, await self.db.schedule_bookings(trip.id))
        signature = alert_signature(trip, affected)
        if await self.db.get_alert_signature(trip.id) == signature:
            return

        header = texts.OVERBOOKING_ALERT.format(
            dt=timeutils.format_datetime(trip.trip_datetime),
            total=trip.total_seats, cars=trip.cars_count, booked=trip.booked_seats,
        )
        messages = split_blocks(
            [header] + [f"{n}. {client_line(b)}" for n, b in enumerate(affected, 1)]
        )
        for index, message in enumerate(messages):
            markup = notify_kb(trip.id) if index == len(messages) - 1 else None
            result = await safe_send(
                self.bot, self.config.admin_id, message, reply_markup=markup
            )
            if result is not SendResult.SENT:
                logger.error("Тревога об овербукинге не доставлена админу, повторим позже")
                return
        await self.db.save_alert_signature(trip.id, signature)

    async def notify_overbooked(self, schedule_id: int) -> NotifyReport | None:
        async with self._lock:
            trip = await self.db.get_schedule(schedule_id)
            if trip is None or trip.free_seats >= 0 or trip.trip_datetime <= timeutils.now():
                return None

            report = NotifyReport(trip=trip, sent=0, skipped=0, failed=[])
            for booking in overbooked_bookings(
                trip, await self.db.schedule_bookings(trip.id)
            ):
                try:
                    await self._notify_client(trip, booking, report)
                except Exception:
                    logger.exception("Не удалось уведомить клиента по брони %s", booking.id)
                    report.failed.append(booking)
            return report

    async def close_trip(self, trip_time: datetime) -> tuple[Schedule, list[Booking]] | None:
        async with self._lock:
            trip = await self.db.find_schedule(trip_time)
            if trip is None or trip_time <= timeutils.now():
                return None
            if trip.cars_count:
                await self.db.save_schedule(trip_time, 0, trip.seats_per_car)
                await self.db.clear_overbooking(trip.id)
                trip = await self.db.get_schedule(trip.id)
            bookings = await self.db.schedule_bookings(trip.id)
            if bookings:
                await self.db.save_alert_signature(trip.id, alert_signature(trip, bookings))
            return trip, bookings

    async def notify_closed(self, schedule_id: int, stamp: str) -> NotifyReport | None:
        async with self._lock:
            trip = await self.db.get_schedule(schedule_id)
            if (
                trip is None or trip.cars_count or trip_stamp(trip.trip_datetime) != stamp
                or trip.trip_datetime <= timeutils.now()
            ):
                return None
            report = NotifyReport(trip=trip, sent=0, skipped=0, failed=[])
            for booking in await self.db.schedule_bookings(trip.id):
                try:
                    await self._notify_client(trip, booking, report, texts.TRIP_CLOSED_CLIENT)
                except Exception:
                    logger.exception("Не удалось уведомить клиента по брони %s", booking.id)
                    report.failed.append(booking)
            return report

    async def delete_trip(
        self, schedule_id: int, stamp: str
    ) -> tuple[Schedule, DeleteReport] | None:
        async with self._lock:
            trip = await self.db.get_schedule(schedule_id)
            if trip is None or trip_stamp(trip.trip_datetime) != stamp:
                return None
            bookings = await self.db.delete_schedule(trip.id, trip.trip_datetime, timeutils.now())
            if bookings is None:
                return None
            text = texts.TRIP_DELETED_CLIENT.format(
                dt=timeutils.format_datetime(trip.trip_datetime)
            )
            report = DeleteReport(sent=0, failed=[])
            for booking in bookings:
                try:
                    result = await safe_send(
                        self.bot, booking.user_id, text,
                        reply_markup=admin_chat_kb(self.config.admin_username),
                    )
                except Exception:
                    logger.exception("Не удалось уведомить клиента %s об отмене", booking.user_id)
                    result = SendResult.FAILED
                if result is SendResult.SENT:
                    report.sent += 1
                else:
                    report.failed.append(booking)
            return trip, report

    async def _notify_client(
        self, trip: Schedule, booking: Booking, report: NotifyReport,
        template: str = texts.OVERBOOKING_CLIENT,
    ) -> None:
        if not await self.db.claim_notice(booking.id):
            report.skipped += 1
            return
        text = template.format(
            dt=timeutils.format_datetime(trip.trip_datetime),
            count=booking.passengers_count,
        )
        result = await safe_send(
            self.bot, booking.user_id, text,
            reply_markup=admin_chat_kb(self.config.admin_username),
        )
        if result is SendResult.SENT:
            report.sent += 1
        else:
            await self.db.release_notice(booking.id)
            report.failed.append(booking)

    async def send_reminders(self) -> None:
        async with self._lock:
            current = timeutils.now()
            due = [
                b for b in await self.db.unreminded_bookings(current)
                if timeutils.is_within(b.trip_datetime, current, REMIND_BEFORE)
            ]
            if not due:
                return

            no_seat: set[int] = set()
            for schedule_id in {b.schedule_id for b in due}:
                try:
                    trip = await self.db.get_schedule(schedule_id)
                    bookings = await self.db.schedule_bookings(schedule_id)
                    no_seat.update(b.id for b in overbooked_bookings(trip, bookings))
                except Exception:
                    logger.exception("Не удалось проверить места рейса %s", schedule_id)
                    no_seat.update(b.id for b in due if b.schedule_id == schedule_id)

            address = await self.db.get_pickup_address()
            for booking in due:
                if booking.id in no_seat:
                    continue
                try:
                    await self._send_reminder(booking, address)
                except Exception:
                    logger.exception("Не удалось обработать напоминание по брони %s", booking.id)

    async def _send_reminder(self, booking: Booking, address: str) -> None:
        dt = timeutils.format_datetime(booking.trip_datetime)
        result = await safe_send(
            self.bot, booking.user_id,
            texts.REMINDER.format(dt=dt, count=booking.passengers_count, address=address),
        )
        if result is SendResult.FAILED:
            return
        await self.db.mark_reminded(booking.id)
        if result is SendResult.UNREACHABLE:
            await safe_send(
                self.bot, self.config.admin_id,
                texts.REMINDER_FAILED.format(dt=dt, client=client_line(booking)),
            )

    async def send_visa_reminders(self) -> None:
        async with self._lock:
            for reminder_id, user_id in await self.db.due_visa_reminders(timeutils.now()):
                try:
                    result = await safe_send(
                        self.bot, user_id, texts.VISA_REMINDER, reply_markup=book_kb()
                    )
                    if result is not SendResult.FAILED:
                        await self.db.mark_visa_reminder_sent(reminder_id, timeutils.now())
                except Exception:
                    logger.exception("Не удалось обработать напоминание %s", reminder_id)
