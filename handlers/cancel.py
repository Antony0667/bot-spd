from aiogram import F, Router
from aiogram.filters import Command, or_f
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

import texts
from database import Database
from .common import show_start_screen


async def cancel_action(message: Message, state: FSMContext, db: Database) -> None:
    await state.clear()
    await show_start_screen(message, db)


def create_router() -> Router:
    router = Router(name="cancel")
    router.message.register(cancel_action, or_f(Command("cancel"), F.text == texts.BTN_CANCEL))
    return router
