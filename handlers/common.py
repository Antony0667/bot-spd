from aiogram import Bot
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message, ReplyKeyboardMarkup

import texts
import timeutils
from database import Database
from keyboards import bottom_kb, cancel_only_kb, main_menu_kb
from states import BookingStates
from .reminder import VISA_REMINDER_DELAY


async def user_bottom_kb(db: Database, user_id: int) -> ReplyKeyboardMarkup:
    booking = await db.latest_booking(user_id, timeutils.now() - VISA_REMINDER_DELAY)
    return cancel_only_kb() if booking is None else bottom_kb()


async def show_main_menu(bot: Bot, chat_id: int) -> None:
    await bot.send_message(chat_id, texts.MAIN_MENU, reply_markup=main_menu_kb())


async def show_start_screen(message: Message, db: Database) -> None:
    keyboard = await user_bottom_kb(db, message.from_user.id)
    await message.answer(texts.BOTTOM_HINT, reply_markup=keyboard)
    await show_main_menu(message.bot, message.chat.id)


async def reset_dialog(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    if await state.get_state() == BookingStates.phone.state:
        await callback.bot.send_message(
            callback.from_user.id,
            texts.PHONE_ABORTED,
            reply_markup=await user_bottom_kb(db, callback.from_user.id),
        )
    await state.clear()
