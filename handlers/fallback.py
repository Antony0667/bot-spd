from aiogram import Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

import texts
from database import Database
from .common import show_main_menu, user_bottom_kb


async def unknown_message(message: Message, state: FSMContext, db: Database) -> None:
    await state.clear()
    await message.answer(texts.UNKNOWN, reply_markup=await user_bottom_kb(db, message.from_user.id))
    await show_main_menu(message.bot, message.chat.id, db)


async def stale_callback(callback: CallbackQuery) -> None:
    await callback.answer(texts.STALE_BUTTON, show_alert=True)


def create_router() -> Router:
    router = Router(name="fallback")
    router.message.register(unknown_message)
    router.callback_query.register(stale_callback)
    return router
