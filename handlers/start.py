from aiogram import Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from config import Config
from database import Database
from services.commands import set_admin_commands
from .common import show_start_screen


async def cmd_start(
    message: Message, state: FSMContext, config: Config, db: Database
) -> None:
    await state.clear()
    await show_start_screen(message, db)
    if message.from_user.id in config.admin_ids:
        await set_admin_commands(message.bot, message.from_user.id)


def create_router() -> Router:
    router = Router(name="start")
    router.message.register(cmd_start, CommandStart())
    return router
