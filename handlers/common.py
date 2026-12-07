from aiogram import Bot
from aiogram.types import Message, ReplyKeyboardMarkup

import texts
import timeutils
from database import Database
from keyboards import bottom_kb, cancel_only_kb, main_menu_kb
from limits import VISA_REMINDER_DELAY


async def user_bottom_kb(db: Database, user_id: int) -> ReplyKeyboardMarkup:
    booking = await db.latest_booking(user_id, timeutils.now() - VISA_REMINDER_DELAY)
    return cancel_only_kb() if booking is None else bottom_kb()


async def show_main_menu(bot: Bot, chat_id: int, db: Database) -> None:
    current = timeutils.now()
    last_day = timeutils.last_booking_date(current.date())
    prices = {
        t.price for t in await db.upcoming_schedules(current)
        if t.cars_count and t.trip_datetime.date() <= last_day
    }
    if not prices:
        price = texts.PRICE_ON_CHOICE
    elif len(prices) == 1:
        price = texts.PRICE_SINGLE.format(price=min(prices))
    else:
        price = texts.PRICE_RANGE.format(low=min(prices), high=max(prices))
    text = texts.MAIN_MENU.format(price=price)
    await bot.send_message(chat_id, text, reply_markup=main_menu_kb())


async def show_start_screen(message: Message, db: Database) -> None:
    keyboard = await user_bottom_kb(db, message.from_user.id)
    await message.answer(texts.BOTTOM_HINT, reply_markup=keyboard)
    await show_main_menu(message.bot, message.chat.id, db)
