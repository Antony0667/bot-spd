import re
from contextlib import suppress
from datetime import date

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

import texts
import timeutils
from database import Database, Schedule
from keyboards import (
    AdminCallback,
    CancelNotifyCallback,
    DeleteTripCallback,
    MonthCallback,
    NotifyCallback,
    admin_menu_kb,
    back_to_months_kb,
    cancel_notify_kb,
    delete_trip_kb,
    months_kb,
    price_target_kb,
)
from limits import MAX_ADDRESS, MAX_CARS, MAX_PRICE, MAX_SEATS
from services.monitor import Monitor, NotifyReport
from services.notifier import client_line, send_sequence, split_blocks, split_by_days
from services.sheets import SheetsSync
from states import AdminStates


def _parse_number(text: str | None, low: int, high: int) -> int | None:
    text = (text or "").strip()
    if re.fullmatch(r"[0-9]{1,3}", text) and low <= int(text) <= high:
        return int(text)
    return None


async def _show_admin_menu(message: Message) -> None:
    await message.answer(texts.ADMIN_MENU, reply_markup=admin_menu_kb())


async def cmd_admin(message: Message, state: FSMContext) -> None:
    await state.clear()
    await _show_admin_menu(message)


async def ask_datetime(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await state.clear()
    await state.set_state(AdminStates.trip_datetime)
    await callback.bot.send_message(callback.from_user.id, texts.ADMIN_ASK_DATETIME)


async def enter_datetime(message: Message, state: FSMContext, db: Database) -> None:
    trip = timeutils.parse_datetime((message.text or "").strip())
    if trip is None:
        await message.answer(texts.ADMIN_BAD_DATETIME)
        return
    if trip <= timeutils.now():
        await message.answer(texts.ADMIN_PAST_DATETIME)
        return

    existing = await db.find_schedule(trip)
    dt = timeutils.format_datetime(trip)
    await state.update_data(trip=timeutils.to_iso(trip), min_cars=0 if existing else 1)
    await state.set_state(AdminStates.cars)
    if existing:
        await message.answer(texts.ADMIN_EXISTING.format(
            dt=dt, cars=existing.cars_count, seats=existing.seats_per_car,
            booked=existing.booked_seats, max_cars=MAX_CARS,
        ))
    else:
        await message.answer(texts.ADMIN_ASK_CARS.format(dt=dt, max_cars=MAX_CARS))


async def enter_cars(
    message: Message, state: FSMContext, monitor: Monitor, sheets: SheetsSync
) -> None:
    min_cars = (await state.get_data())["min_cars"]
    cars = _parse_number(message.text, min_cars, MAX_CARS)
    if cars is None:
        await message.answer(texts.ADMIN_BAD_CARS.format(min_cars=min_cars, max_cars=MAX_CARS))
        return
    if cars == 0:
        await _close_trip(message, state, monitor, sheets)
        return
    await state.update_data(cars=cars)
    await state.set_state(AdminStates.seats)
    await message.answer(texts.ADMIN_ASK_SEATS.format(max_seats=MAX_SEATS))


async def _close_trip(
    message: Message, state: FSMContext, monitor: Monitor, sheets: SheetsSync
) -> None:
    trip_time = timeutils.from_iso((await state.get_data())["trip"])
    await state.clear()
    closed = await monitor.close_trip(trip_time)
    sheets.request()
    if closed is None:
        await message.answer(texts.ADMIN_DELETE_GONE)
    else:
        trip, bookings = closed
        saved = texts.ADMIN_CLOSED.format(
            dt=timeutils.format_datetime(trip.trip_datetime), booked=trip.booked_seats
        )
        if bookings:
            lines = [f"{n}. {client_line(b)}" for n, b in enumerate(bookings, 1)]
            await send_sequence(
                message.bot, message.chat.id,
                split_blocks([saved, texts.ADMIN_CLOSED_CLIENTS, *lines]),
                reply_markup=cancel_notify_kb(trip.id, trip.trip_datetime),
            )
        else:
            await message.answer(saved)
    await _show_admin_menu(message)


async def enter_seats(
    message: Message, state: FSMContext, db: Database, monitor: Monitor, sheets: SheetsSync
) -> None:
    seats = _parse_number(message.text, 1, MAX_SEATS)
    if seats is None:
        await message.answer(texts.ADMIN_BAD_SEATS.format(max_seats=MAX_SEATS))
        return

    data = await state.get_data()
    await state.clear()
    trip_time = timeutils.from_iso(data["trip"])
    if trip_time <= timeutils.now():
        await message.answer(texts.ADMIN_PAST_DATETIME)
        await _show_admin_menu(message)
        return

    schedule_id = await db.save_schedule(trip_time, data["cars"], seats)
    sheets.request()
    trip = await db.get_schedule(schedule_id)
    reply = texts.ADMIN_SAVED.format(
        dt=timeutils.format_datetime(trip.trip_datetime), cars=trip.cars_count,
        seats=trip.seats_per_car, total=trip.total_seats, booked=trip.booked_seats,
    )
    if trip_time.date() > timeutils.last_booking_date(timeutils.now().date()):
        reply += texts.ADMIN_FAR_TRIP
    await message.answer(reply)
    await monitor.check_schedules()
    await _show_admin_menu(message)


async def ask_delete(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await state.clear()
    await state.set_state(AdminStates.delete_datetime)
    await callback.bot.send_message(callback.from_user.id, texts.ADMIN_ASK_DELETE)


async def enter_delete_datetime(message: Message, state: FSMContext, db: Database) -> None:
    trip_time = timeutils.parse_datetime((message.text or "").strip())
    if trip_time is None:
        await message.answer(texts.ADMIN_BAD_DATETIME)
        return
    if trip_time <= timeutils.now():
        await message.answer(texts.ADMIN_DELETE_PAST)
        return
    trip = await db.find_schedule(trip_time)
    dt = timeutils.format_datetime(trip_time)
    if trip is None:
        await message.answer(texts.ADMIN_TRIP_NOT_FOUND.format(dt=dt))
        return
    await state.clear()
    clients = len(await db.schedule_bookings(trip.id))
    await message.answer(
        texts.ADMIN_DELETE_CONFIRM.format(dt=dt, clients=clients, seats=trip.booked_seats),
        reply_markup=delete_trip_kb(trip.id, trip.trip_datetime),
    )


async def abort_delete(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await state.clear()
    with suppress(TelegramAPIError):
        await callback.bot.edit_message_reply_markup(
            chat_id=callback.message.chat.id,
            message_id=callback.message.message_id,
            reply_markup=None,
        )
    await callback.bot.send_message(
        callback.from_user.id, texts.ADMIN_DELETE_ABORTED, reply_markup=admin_menu_kb()
    )


async def confirm_delete(
    callback: CallbackQuery, callback_data: DeleteTripCallback, state: FSMContext,
    monitor: Monitor, sheets: SheetsSync,
) -> None:
    await callback.answer()
    await state.clear()
    deleted = await monitor.delete_trip(callback_data.schedule_id, callback_data.stamp)
    sheets.request()
    if deleted is None:
        blocks = [texts.ADMIN_DELETE_GONE]
    else:
        trip, report = deleted
        blocks = [texts.ADMIN_DELETED.format(
            dt=timeutils.format_datetime(trip.trip_datetime), count=report.sent
        )]
        if report.failed:
            blocks.append(texts.NOTIFY_FAILED)
            blocks.extend(client_line(b) for b in report.failed)
    await send_sequence(
        callback.bot, callback.from_user.id, split_blocks(blocks), reply_markup=admin_menu_kb()
    )


async def ask_address(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    await callback.answer()
    await state.clear()
    await state.set_state(AdminStates.address)
    await callback.bot.send_message(
        callback.from_user.id,
        texts.ADMIN_ASK_ADDRESS.format(address=await db.get_pickup_address()),
    )


async def enter_address(
    message: Message, state: FSMContext, db: Database, sheets: SheetsSync
) -> None:
    address = (message.text or "").strip()
    if not address or address.startswith("/") or len(address) > MAX_ADDRESS:
        await message.answer(texts.ADMIN_BAD_ADDRESS.format(limit=MAX_ADDRESS))
        return
    await db.set_pickup_address(address)
    sheets.request()
    await state.clear()
    reply = texts.ADMIN_ADDRESS_SAVED.format(address=address)
    own = sum(t.address_override is not None for t in await db.upcoming_schedules(timeutils.now()))
    if own:
        reply += texts.ADMIN_ADDRESS_OWN.format(count=own)
    await message.answer(reply)
    await _show_admin_menu(message)


async def ask_price(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    await callback.answer()
    await state.clear()
    await callback.bot.send_message(
        callback.from_user.id, texts.ADMIN_CHOOSE_PRICE,
        reply_markup=price_target_kb(await db.get_price()),
    )


async def ask_common_price(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    await callback.answer()
    await state.clear()
    await state.set_state(AdminStates.price_value)
    await callback.bot.send_message(
        callback.from_user.id,
        texts.ADMIN_ASK_PRICE_COMMON.format(price=await db.get_price(), max_price=MAX_PRICE),
    )


async def ask_price_target(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await state.clear()
    await state.set_state(AdminStates.price_target)
    await callback.bot.send_message(callback.from_user.id, texts.ADMIN_ASK_PRICE_TARGET)


async def enter_price_target(message: Message, state: FSMContext, db: Database) -> None:
    text = (message.text or "").strip()
    moment = timeutils.parse_datetime(text)
    day = timeutils.parse_date(text)
    if moment is None and day is None:
        await message.answer(texts.ADMIN_BAD_PRICE_TARGET)
        return
    trips = [
        t for t in await db.upcoming_schedules(timeutils.now())
        if t.trip_datetime == moment or t.trip_datetime.date() == day
    ]
    if not trips:
        await message.answer(texts.ADMIN_PRICE_NO_TRIPS.format(target=text))
        return
    await state.update_data(trips=[timeutils.to_iso(t.trip_datetime) for t in trips], target=text)
    await state.set_state(AdminStates.price_value)
    lines = [
        texts.ADMIN_PRICE_LINE.format(
            dt=timeutils.format_datetime(t.trip_datetime), price=t.price
        )
        for t in trips
    ]
    await message.answer(texts.ADMIN_ASK_PRICE_TRIP.format(
        trips="\n".join(lines), max_price=MAX_PRICE, price=await db.get_price()
    ))


async def enter_price(
    message: Message, state: FSMContext, db: Database, sheets: SheetsSync
) -> None:
    data = await state.get_data()
    trips = data.get("trips")
    low = 0 if trips else 1
    text = (message.text or "").strip()
    if not re.fullmatch(r"[0-9]{1,7}", text) or not low <= int(text) <= MAX_PRICE:
        await message.answer(texts.ADMIN_BAD_PRICE.format(low=low, max_price=MAX_PRICE))
        return
    price = int(text)
    await state.clear()
    if not trips:
        await db.set_price(price)
        reply = texts.ADMIN_PRICE_SAVED_COMMON.format(price=price)
    else:
        count = await db.set_trip_prices(
            [timeutils.from_iso(t) for t in trips], price or None, timeutils.now()
        )
        template = texts.ADMIN_PRICE_SAVED_TRIP if price else texts.ADMIN_PRICE_RESET
        reply = template.format(target=data["target"], price=price, count=count)
    sheets.request()
    await message.answer(reply)
    await _show_admin_menu(message)


async def sync_sheets(callback: CallbackQuery, state: FSMContext, sheets: SheetsSync) -> None:
    await callback.answer()
    await state.clear()
    if sheets.enabled:
        await callback.bot.send_message(callback.from_user.id, texts.ADMIN_SYNC_STARTED)
    report = await sheets.sync()
    if not sheets.enabled:
        text = report.error
    elif report.error:
        text = texts.ADMIN_SYNC_FAILED.format(error=report.error)
    else:
        text = texts.ADMIN_SYNC_OK.format(
            applied=report.applied, trips=report.schedule_rows, bookings=report.booking_rows
        )
    await callback.bot.send_message(callback.from_user.id, text, reply_markup=admin_menu_kb())


async def choose_month(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    await callback.answer()
    await state.clear()
    trips = await db.upcoming_schedules(timeutils.now())
    if not trips:
        await callback.bot.send_message(callback.from_user.id, texts.ADMIN_NO_TRIPS)
        return
    months = sorted({(t.trip_datetime.year, t.trip_datetime.month) for t in trips})
    await callback.bot.send_message(
        callback.from_user.id, texts.ADMIN_CHOOSE_MONTH, reply_markup=months_kb(months)
    )


async def _trip_block(db: Database, trip: Schedule) -> str:
    lines = [texts.ADMIN_TRIP_HEADER.format(
        dt=timeutils.format_datetime(trip.trip_datetime), cars=trip.cars_count,
        booked=trip.booked_seats, free=max(trip.free_seats, 0), price=trip.price,
    )]
    if trip.free_seats < 0:
        lines.append(texts.ADMIN_TRIP_OVERBOOKED.format(count=-trip.free_seats))
    bookings = await db.schedule_bookings(trip.id)
    lines.extend(f"  {number}. {client_line(b)}" for number, b in enumerate(bookings, 1))
    if not bookings:
        lines.append(texts.ADMIN_TRIP_NO_CLIENTS)
    return "\n".join(lines)


async def show_month(
    callback: CallbackQuery, callback_data: MonthCallback, state: FSMContext, db: Database
) -> None:
    await callback.answer()
    await state.clear()
    period = (callback_data.year, callback_data.month)
    trips = [
        t for t in await db.upcoming_schedules(timeutils.now())
        if (t.trip_datetime.year, t.trip_datetime.month) == period
    ]
    title = timeutils.format_month(*period)
    if trips:
        days: dict[date, list[str]] = {}
        for trip in trips:
            days.setdefault(trip.trip_datetime.date(), []).append(await _trip_block(db, trip))
        messages = split_by_days(
            texts.ADMIN_MONTH_HEADER.format(month=title),
            list(days.values()),
            texts.ADMIN_DAY_SEPARATOR,
        )
    else:
        messages = [texts.ADMIN_MONTH_EMPTY.format(month=title)]

    await send_sequence(
        callback.bot, callback.from_user.id, messages, reply_markup=back_to_months_kb()
    )


async def notify_closed(
    callback: CallbackQuery, callback_data: CancelNotifyCallback, monitor: Monitor
) -> None:
    await callback.answer()
    report = await monitor.notify_closed(callback_data.schedule_id, callback_data.stamp)
    if report is None:
        await callback.bot.send_message(callback.from_user.id, texts.CANCEL_NOTIFY_OUTDATED)
        return
    await _send_notify_report(callback, report)


async def _send_notify_report(callback: CallbackQuery, report: NotifyReport) -> None:
    blocks = [texts.NOTIFY_REPORT.format(
        dt=timeutils.format_datetime(report.trip.trip_datetime),
        sent=report.sent, skipped=report.skipped,
    )]
    if report.failed:
        blocks.append(texts.NOTIFY_FAILED)
        blocks.extend(client_line(b) for b in report.failed)
    for text in split_blocks(blocks):
        await callback.bot.send_message(callback.from_user.id, text)


async def notify_clients(
    callback: CallbackQuery, callback_data: NotifyCallback, monitor: Monitor
) -> None:
    await callback.answer()
    report = await monitor.notify_overbooked(callback_data.schedule_id)
    if report is None:
        await callback.bot.send_message(callback.from_user.id, texts.OVERBOOKING_RESOLVED)
        return
    await _send_notify_report(callback, report)


def create_router(admin_id: int) -> Router:
    router = Router(name="admin")
    router.message.filter(F.from_user.id == admin_id)
    router.callback_query.filter(F.from_user.id == admin_id)

    router.message.register(cmd_admin, Command("admin"))
    router.callback_query.register(ask_delete, AdminCallback.filter(F.action == "delete"))
    router.callback_query.register(abort_delete, AdminCallback.filter(F.action == "delete_abort"))
    router.callback_query.register(confirm_delete, DeleteTripCallback.filter())
    router.callback_query.register(notify_closed, CancelNotifyCallback.filter())
    router.callback_query.register(ask_datetime, AdminCallback.filter(F.action == "schedule"))
    router.callback_query.register(ask_address, AdminCallback.filter(F.action == "address"))
    router.callback_query.register(choose_month, AdminCallback.filter(F.action == "bookings"))
    router.callback_query.register(show_month, MonthCallback.filter())
    router.callback_query.register(ask_price, AdminCallback.filter(F.action == "price"))
    router.callback_query.register(
        ask_common_price, AdminCallback.filter(F.action == "price_common")
    )
    router.callback_query.register(
        ask_price_target, AdminCallback.filter(F.action == "price_trip")
    )
    router.callback_query.register(sync_sheets, AdminCallback.filter(F.action == "sync"))
    router.callback_query.register(notify_clients, NotifyCallback.filter())
    router.message.register(enter_datetime, AdminStates.trip_datetime)
    router.message.register(enter_cars, AdminStates.cars)
    router.message.register(enter_seats, AdminStates.seats)
    router.message.register(enter_address, AdminStates.address)
    router.message.register(enter_delete_datetime, AdminStates.delete_datetime)
    router.message.register(enter_price_target, AdminStates.price_target)
    router.message.register(enter_price, AdminStates.price_value)
    return router
