import re
from datetime import date

from aiogram import Bot, F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message, User

import texts
import timeutils
from config import Config
from database import BookingResult, Database, Schedule
from keyboards import (
    DateCallback,
    MenuCallback,
    TripCallback,
    bottom_kb,
    dates_kb,
    trip_stamp,
    trips_kb,
)
from services.notifier import send_sequence, split_blocks
from services.sheets import SheetsSync
from states import BookingStates
from .common import show_main_menu, show_start_screen, user_bottom_kb

MAX_PASSENGERS = 8
MAX_ACTIVE_BOOKINGS = 4


async def _available_trips(db: Database, passengers: int = 1) -> list[Schedule]:
    current = timeutils.now()
    last_day = timeutils.last_booking_date(current.date())
    return [
        t for t in await db.upcoming_schedules(current)
        if t.trip_datetime.date() <= last_day and t.free_seats >= passengers
    ]


def _booking_limit(user_id: int, config: Config) -> int | None:
    return None if user_id in config.admin_ids else MAX_ACTIVE_BOOKINGS


async def _available_trip(db: Database, schedule_id: int) -> Schedule | None:
    trips = await _available_trips(db)
    return next((t for t in trips if t.id == schedule_id), None)


async def _ask_date(
    bot: Bot, chat_id: int, state: FSMContext, db: Database, prompt: str = texts.ASK_DATE
) -> None:
    days = sorted({t.trip_datetime.date() for t in await _available_trips(db)})
    if not days:
        await state.clear()
        await bot.send_message(chat_id, texts.NO_DATES)
        await show_main_menu(bot, chat_id)
        return
    await state.set_state(BookingStates.date)
    await bot.send_message(chat_id, prompt, reply_markup=dates_kb(days))


async def _show_trips(
    bot: Bot, chat_id: int, state: FSMContext, db: Database, day: date
) -> None:
    trips = [t for t in await _available_trips(db) if t.trip_datetime.date() == day]
    value = timeutils.format_date(day)
    if not trips:
        await _ask_date(bot, chat_id, state, db, texts.NO_SEATS_ON_DATE.format(date=value))
        return
    await state.set_state(BookingStates.time)
    lines = [
        texts.TRIP_LINE.format(
            time=t.trip_datetime.strftime("%H:%M"), address=t.address,
            price=t.price, free=t.free_seats,
        )
        for t in trips
    ]
    await send_sequence(
        bot, chat_id, split_blocks([texts.ASK_TIME.format(date=value), *lines]),
        reply_markup=trips_kb(trips),
    )


def _is_allowed_day(day: date | None) -> bool:
    if day is None:
        return False
    today = timeutils.now().date()
    return today <= day <= timeutils.last_booking_date(today)


async def start_booking(
    callback: CallbackQuery, state: FSMContext, db: Database, config: Config
) -> None:
    await callback.answer()
    await state.clear()
    limit = _booking_limit(callback.from_user.id, config)
    if limit is not None:
        if len(await db.user_bookings(callback.from_user.id, timeutils.now())) >= limit:
            await callback.bot.send_message(callback.from_user.id, texts.BOOKING_LIMIT)
            await show_main_menu(callback.bot, callback.from_user.id)
            return
    await _ask_date(callback.bot, callback.from_user.id, state, db)


def _passenger_limit(trip: Schedule) -> int:
    return max(1, min(trip.free_seats, MAX_PASSENGERS))


async def enter_passengers(
    message: Message, state: FSMContext, db: Database, config: Config, sheets: SheetsSync
) -> None:
    data = await state.get_data()
    trip = await db.get_schedule(data["schedule_id"])
    if (
        trip is None or trip.trip_datetime <= timeutils.now() or trip.free_seats < 1
        or trip_stamp(trip.trip_datetime) != data["stamp"]
    ):
        await message.answer(texts.TRIP_GONE)
        await _ask_date(message.bot, message.chat.id, state, db)
        return
    if trip.price != data["price"]:
        await message.answer(texts.PRICE_CHANGED)
        await _show_trips(message.bot, message.chat.id, state, db, trip.trip_datetime.date())
        return
    text = (message.text or "").strip()
    limit = _passenger_limit(trip)
    if not re.fullmatch(r"[0-9]{1,2}", text) or not 1 <= int(text) <= MAX_PASSENGERS:
        await message.answer(texts.BAD_PASSENGERS.format(limit=limit))
        return
    passengers = int(text)
    if passengers > trip.free_seats:
        await message.answer(texts.NOT_ENOUGH_SEATS.format(free=trip.free_seats))
        return
    await _save_booking(message.bot, message.from_user, state, db, config, sheets, trip, passengers)


async def reject_typed_date(message: Message, state: FSMContext, db: Database) -> None:
    await _ask_date(message.bot, message.chat.id, state, db, texts.USE_DATE_BUTTONS)


async def pick_date(
    callback: CallbackQuery, callback_data: DateCallback, state: FSMContext, db: Database
) -> None:
    await callback.answer()
    day = timeutils.parse_date(callback_data.day)
    if not _is_allowed_day(day):
        await _ask_date(callback.bot, callback.from_user.id, state, db)
        return
    await _show_trips(callback.bot, callback.from_user.id, state, db, day)


async def pick_trip(
    callback: CallbackQuery,
    callback_data: TripCallback,
    state: FSMContext,
    db: Database,
) -> None:
    trip = await _available_trip(db, callback_data.schedule_id)
    if trip is None or trip_stamp(trip.trip_datetime) != callback_data.stamp:
        await callback.answer(texts.TRIP_UNAVAILABLE, show_alert=True)
        await _ask_date(callback.bot, callback.from_user.id, state, db)
        return
    if trip.price != callback_data.price:
        await callback.answer(texts.PRICE_CHANGED, show_alert=True)
        await _show_trips(
            callback.bot, callback.from_user.id, state, db, trip.trip_datetime.date()
        )
        return
    if await db.has_booking(callback.from_user.id, trip.id):
        await callback.answer(texts.ALREADY_BOOKED, show_alert=True)
        return

    await callback.answer()
    await state.update_data(
        schedule_id=trip.id, stamp=trip_stamp(trip.trip_datetime), price=trip.price
    )
    await state.set_state(BookingStates.passengers)
    await callback.bot.send_message(
        callback.from_user.id,
        texts.TRIP_CARD.format(
            date=timeutils.format_date(trip.trip_datetime.date()),
            time=trip.trip_datetime.strftime("%H:%M"),
            price=trip.price, address=trip.address, free=trip.free_seats,
        ) + "\n\n" + texts.ASK_PASSENGERS.format(
            free=trip.free_seats, limit=_passenger_limit(trip)
        ),
    )


async def _answer_stale(
    callback: CallbackQuery, db: Database, schedule_id: int, stamp: str | None = None
) -> None:
    trip = await _available_trip(db, schedule_id)
    alive = trip is not None and stamp in (None, trip_stamp(trip.trip_datetime))
    await callback.answer(
        texts.STALE_BUTTON if alive else texts.TRIP_UNAVAILABLE, show_alert=True
    )


async def stale_trip(callback: CallbackQuery, db: Database) -> None:
    try:
        data = TripCallback.unpack(callback.data)
    except (TypeError, ValueError):
        await callback.answer(texts.TRIP_UNAVAILABLE, show_alert=True)
        return
    await _answer_stale(callback, db, data.schedule_id, data.stamp)


async def _save_booking(
    bot: Bot, user: User, state: FSMContext, db: Database, config: Config,
    sheets: SheetsSync, trip: Schedule, passengers: int,
) -> None:
    result = await db.create_booking(
        user_id=user.id,
        username=user.username,
        first_name=user.first_name,
        phone=texts.PHONE_NOT_GIVEN,
        schedule_id=trip.id,
        passengers=passengers,
        current=timeutils.now(),
        max_active=_booking_limit(user.id, config),
        expected_trip=trip.trip_datetime,
        expected_price=trip.price,
    )

    if result is BookingResult.OK:
        sheets.request()
        await state.clear()
        await state.set_state(BookingStates.reminder)
        await state.update_data(schedule_id=trip.id)
        await bot.send_message(
            user.id,
            texts.BOOKING_CONFIRMED.format(
                dt=timeutils.format_datetime(trip.trip_datetime),
                count=passengers,
                price=trip.price,
                total=trip.price * passengers,
                address=trip.address,
            ),
            reply_markup=bottom_kb(),
        )
        await bot.send_message(user.id, texts.OFFER_REMINDER, reply_markup=bottom_kb())
    elif result is BookingResult.DUPLICATE:
        await state.clear()
        await bot.send_message(
            user.id, texts.ALREADY_BOOKED, reply_markup=await user_bottom_kb(db, user.id)
        )
        await show_main_menu(bot, user.id)
    elif result is BookingResult.LIMIT:
        await state.clear()
        await bot.send_message(
            user.id, texts.BOOKING_LIMIT, reply_markup=await user_bottom_kb(db, user.id)
        )
        await show_main_menu(bot, user.id)
    elif result is BookingResult.PRICE_CHANGED:
        await bot.send_message(user.id, texts.PRICE_CHANGED)
        await _show_trips(bot, user.id, state, db, trip.trip_datetime.date())
    else:
        await bot.send_message(
            user.id, texts.TRIP_GONE, reply_markup=await user_bottom_kb(db, user.id)
        )
        await _ask_date(bot, user.id, state, db)


async def require_reminder_button(message: Message, state: FSMContext, db: Database) -> None:
    schedule_id = (await state.get_data())["schedule_id"]
    if not await db.has_booking(message.from_user.id, schedule_id):
        await state.clear()
        await show_start_screen(message, db)
        return
    await message.answer(texts.PRESS_REMINDER, reply_markup=bottom_kb())


def create_router() -> Router:
    router = Router(name="booking")
    router.callback_query.register(start_booking, MenuCallback.filter(F.action == "book"))
    date_or_time = StateFilter(BookingStates.date, BookingStates.time)
    choosing = StateFilter(BookingStates.date, BookingStates.time, BookingStates.passengers)
    router.callback_query.register(pick_date, DateCallback.filter(), choosing)
    router.callback_query.register(pick_trip, TripCallback.filter(), choosing)
    router.message.register(enter_passengers, BookingStates.passengers)
    router.message.register(reject_typed_date, date_or_time)
    router.message.register(require_reminder_button, BookingStates.reminder)
    router.callback_query.register(stale_trip, F.data.startswith("trip:"))
    return router
