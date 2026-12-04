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
    SkipPhoneCallback,
    TripCallback,
    bottom_kb,
    dates_kb,
    phone_kb,
    skip_phone_kb,
    trip_stamp,
    trips_kb,
)
from states import BookingStates
from .common import reset_dialog, show_main_menu, user_bottom_kb

MAX_PASSENGERS = 10
MAX_ACTIVE_BOOKINGS = 4


async def _available_trips(db: Database, passengers: int) -> list[Schedule]:
    current = timeutils.now()
    last_day = timeutils.last_booking_date(current.date())
    return [
        t for t in await db.upcoming_schedules(current)
        if t.trip_datetime.date() <= last_day and t.free_seats >= passengers
    ]


def _booking_limit(user_id: int, config: Config) -> int | None:
    return None if user_id == config.admin_id else MAX_ACTIVE_BOOKINGS


async def _available_trip(db: Database, schedule_id: int, passengers: int) -> Schedule | None:
    trips = await _available_trips(db, passengers)
    return next((t for t in trips if t.id == schedule_id), None)


async def _ask_date(
    bot: Bot, chat_id: int, state: FSMContext, db: Database, prompt: str = texts.ASK_DATE
) -> None:
    passengers = (await state.get_data())["passengers"]
    days = sorted({t.trip_datetime.date() for t in await _available_trips(db, passengers)})
    if not days:
        await state.clear()
        await bot.send_message(chat_id, texts.NO_DATES.format(count=passengers))
        await show_main_menu(bot, chat_id)
        return
    await state.set_state(BookingStates.date)
    await bot.send_message(chat_id, prompt, reply_markup=dates_kb(days))


async def _show_trips(
    bot: Bot, chat_id: int, state: FSMContext, db: Database, day: date
) -> None:
    passengers = (await state.get_data())["passengers"]
    trips = [
        t for t in await _available_trips(db, passengers) if t.trip_datetime.date() == day
    ]
    value = timeutils.format_date(day)
    if not trips:
        await _ask_date(bot, chat_id, state, db, texts.NO_SEATS_ON_DATE.format(date=value))
        return
    await state.set_state(BookingStates.time)
    await bot.send_message(chat_id, texts.ASK_TIME.format(date=value), reply_markup=trips_kb(trips))


def _is_allowed_day(day: date | None) -> bool:
    if day is None:
        return False
    today = timeutils.now().date()
    return today <= day <= timeutils.last_booking_date(today)


async def start_booking(
    callback: CallbackQuery, state: FSMContext, db: Database, config: Config
) -> None:
    await callback.answer()
    await reset_dialog(callback, state, db)
    limit = _booking_limit(callback.from_user.id, config)
    if limit is not None:
        if len(await db.user_bookings(callback.from_user.id, timeutils.now())) >= limit:
            await callback.bot.send_message(callback.from_user.id, texts.BOOKING_LIMIT)
            await show_main_menu(callback.bot, callback.from_user.id)
            return
    await state.set_state(BookingStates.passengers)
    await callback.bot.send_message(callback.from_user.id, texts.ASK_PASSENGERS)


async def enter_passengers(message: Message, state: FSMContext, db: Database) -> None:
    text = (message.text or "").strip()
    if not re.fullmatch(r"[0-9]{1,2}", text) or not 1 <= int(text) <= MAX_PASSENGERS:
        await message.answer(texts.BAD_PASSENGERS)
        return
    await state.update_data(passengers=int(text))
    await _ask_date(message.bot, message.chat.id, state, db)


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
    callback: CallbackQuery, callback_data: TripCallback, state: FSMContext, db: Database
) -> None:
    passengers = (await state.get_data())["passengers"]
    trip = await _available_trip(db, callback_data.schedule_id, passengers)
    if trip is None or trip_stamp(trip.trip_datetime) != callback_data.stamp:
        await callback.answer(texts.TRIP_UNAVAILABLE, show_alert=True)
        await _ask_date(callback.bot, callback.from_user.id, state, db)
        return
    if await db.has_booking(callback.from_user.id, trip.id):
        await callback.answer(texts.ALREADY_BOOKED, show_alert=True)
        return

    await callback.answer()
    await state.update_data(
        schedule_id=trip.id, trip_time=timeutils.to_iso(trip.trip_datetime)
    )
    await state.set_state(BookingStates.phone)
    await callback.bot.send_message(
        callback.from_user.id,
        texts.TRIP_CHOSEN.format(
            dt=timeutils.format_datetime(trip.trip_datetime), count=passengers
        ),
        reply_markup=phone_kb(),
    )
    await callback.bot.send_message(
        callback.from_user.id, texts.ASK_PHONE, reply_markup=skip_phone_kb(trip.id)
    )


def normalize_phone(text: str) -> str | None:
    cleaned = re.sub(r"[ ()\-]", "", text.strip())
    return cleaned if re.fullmatch(r"\+?[0-9]{7,15}", cleaned) else None


async def enter_contact(
    message: Message, state: FSMContext, db: Database, config: Config
) -> None:
    contact = message.contact
    if contact.user_id != message.from_user.id:
        await message.answer(texts.FOREIGN_CONTACT)
        return
    phone = normalize_phone(contact.phone_number)
    if phone is None:
        await message.answer(texts.BAD_PHONE)
        return
    phone = phone if phone.startswith("+") else f"+{phone}"
    await _save_booking(message.bot, message.from_user, state, db, config, phone)


async def enter_phone(
    message: Message, state: FSMContext, db: Database, config: Config
) -> None:
    phone = normalize_phone(message.text or "")
    if phone is None:
        await message.answer(texts.BAD_PHONE)
        return
    await _save_booking(message.bot, message.from_user, state, db, config, phone)


async def skip_phone(
    callback: CallbackQuery,
    callback_data: SkipPhoneCallback,
    state: FSMContext,
    db: Database,
    config: Config,
) -> None:
    data = await state.get_data()
    if data.get("schedule_id") != callback_data.schedule_id:
        await _answer_stale(callback, db, callback_data.schedule_id)
        return
    if await _available_trip(db, callback_data.schedule_id, data["passengers"]) is None:
        await callback.answer(texts.TRIP_UNAVAILABLE, show_alert=True)
        await callback.bot.send_message(
            callback.from_user.id,
            texts.TRIP_UNAVAILABLE,
            reply_markup=await user_bottom_kb(db, callback.from_user.id),
        )
        await _ask_date(callback.bot, callback.from_user.id, state, db)
        return
    await callback.answer()
    await _save_booking(
        callback.bot, callback.from_user, state, db, config, texts.PHONE_NOT_GIVEN
    )


async def _answer_stale(
    callback: CallbackQuery, db: Database, schedule_id: int, stamp: str | None = None
) -> None:
    trip = await _available_trip(db, schedule_id, 1)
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


async def stale_skip(
    callback: CallbackQuery, callback_data: SkipPhoneCallback, db: Database
) -> None:
    await _answer_stale(callback, db, callback_data.schedule_id)


async def _save_booking(
    bot: Bot, user: User, state: FSMContext, db: Database, config: Config, phone: str
) -> None:
    data = await state.get_data()
    result = await db.create_booking(
        user_id=user.id,
        username=user.username,
        first_name=user.first_name,
        phone=phone,
        schedule_id=data["schedule_id"],
        passengers=data["passengers"],
        current=timeutils.now(),
        max_active=_booking_limit(user.id, config),
        expected_trip=timeutils.from_iso(data["trip_time"]),
    )

    if result is BookingResult.OK:
        await state.clear()
        trip = await db.get_schedule(data["schedule_id"])
        await bot.send_message(
            user.id,
            texts.BOOKING_CONFIRMED.format(
                dt=timeutils.format_datetime(trip.trip_datetime),
                count=data["passengers"],
                address=await db.get_pickup_address(),
            ),
            reply_markup=bottom_kb(),
        )
        await bot.send_message(user.id, texts.INTRO)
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
    else:
        await bot.send_message(
            user.id, texts.TRIP_GONE, reply_markup=await user_bottom_kb(db, user.id)
        )
        await _ask_date(bot, user.id, state, db)


def create_router() -> Router:
    router = Router(name="booking")
    router.callback_query.register(start_booking, MenuCallback.filter(F.action == "book"))
    date_or_time = StateFilter(BookingStates.date, BookingStates.time)
    router.callback_query.register(pick_date, DateCallback.filter(), date_or_time)
    router.callback_query.register(pick_trip, TripCallback.filter(), BookingStates.time)
    router.message.register(enter_passengers, BookingStates.passengers)
    router.message.register(reject_typed_date, date_or_time)
    router.callback_query.register(skip_phone, SkipPhoneCallback.filter(), BookingStates.phone)
    router.message.register(enter_contact, BookingStates.phone, F.contact)
    router.message.register(enter_phone, BookingStates.phone)
    router.callback_query.register(stale_trip, F.data.startswith("trip:"))
    router.callback_query.register(stale_skip, SkipPhoneCallback.filter())
    return router
