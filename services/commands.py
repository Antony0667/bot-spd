import logging
from collections.abc import Iterable

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault

logger = logging.getLogger(__name__)

USER_COMMANDS = [BotCommand(command="start", description="Главное меню")]
ADMIN_COMMANDS = [*USER_COMMANDS, BotCommand(command="admin", description="Админ-панель")]


async def set_admin_commands(bot: Bot, admin_id: int) -> None:
    try:
        await bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=admin_id))
    except TelegramAPIError as error:
        logger.warning("Не удалось установить меню команд администратора: %s", error)


async def set_commands(bot: Bot, admin_ids: Iterable[int]) -> None:
    await bot.set_my_commands(USER_COMMANDS, scope=BotCommandScopeDefault())
    for admin_id in admin_ids:
        await set_admin_commands(bot, admin_id)
