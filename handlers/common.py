from contextlib import suppress

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message, ReplyKeyboardMarkup

import texts
import timeutils
from database import Database
from keyboards import bottom_kb, cancel_only_kb, main_menu_kb
from limits import VISA_REMINDER_DELAY


async def user_bottom_kb(db: Database, user_id: int) -> ReplyKeyboardMarkup:
    booking = await db.latest_booking(user_id, timeutils.now() - VISA_REMINDER_DELAY)
    return cancel_only_kb() if booking is None else bottom_kb()


async def show_main_menu(bot: Bot, chat_id: int) -> None:
    await bot.send_message(chat_id, texts.MAIN_MENU, reply_markup=main_menu_kb())


async def show_start_screen(message: Message, db: Database) -> None:
    # Одно сообщение не может нести и inline-, и reply-клавиатуру. Нижняя клавиатура остаётся
    # в чате после удаления сообщения, поэтому ставим её служебным сообщением и сразу стираем.
    keyboard = await user_bottom_kb(db, message.from_user.id)
    carrier = await message.answer(texts.KEYBOARD_CARRIER, reply_markup=keyboard)
    with suppress(TelegramAPIError):
        await carrier.delete()
    await show_main_menu(message.bot, message.chat.id)
