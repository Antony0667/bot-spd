import logging

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.types import ErrorEvent

import texts

logger = logging.getLogger(__name__)


async def on_error(event: ErrorEvent) -> bool:
    error = event.exception
    if isinstance(error, TelegramForbiddenError):
        logger.info("Пользователь заблокировал бота: %s", error)
    elif isinstance(error, TelegramBadRequest) and "query is too old" in str(error).lower():
        logger.info("Нажатие на кнопку устарело, пока бот не отвечал")
    elif isinstance(error, (TelegramNetworkError, TelegramRetryAfter)):
        logger.warning("Telegram временно недоступен: %s", error)
    else:
        logger.error("Ошибка при обработке запроса", exc_info=error)
        try:
            if event.update.callback_query:
                await event.update.callback_query.answer(texts.INTERNAL_ERROR, show_alert=True)
            elif event.update.message:
                await event.update.message.answer(texts.INTERNAL_ERROR)
        except TelegramAPIError as notify_error:
            logger.warning("Не удалось сообщить об ошибке: %s", notify_error)
    return True
