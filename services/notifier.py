import asyncio
import logging
from collections.abc import Iterable
from enum import Enum, auto

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)

from database import Booking

logger = logging.getLogger(__name__)

MESSAGE_LIMIT = 3800
REPORT_LIMIT = 2000


class SendResult(Enum):
    SENT = auto()
    UNREACHABLE = auto()
    FAILED = auto()


async def safe_send(bot: Bot, chat_id: int, text: str, **kwargs) -> SendResult:
    for attempt in (1, 2):
        try:
            await bot.send_message(chat_id, text, **kwargs)
            return SendResult.SENT
        except TelegramRetryAfter as error:
            if attempt == 2:
                break
            await asyncio.sleep(error.retry_after)
        except TelegramForbiddenError:
            logger.info("Чат %s недоступен: бот заблокирован", chat_id)
            return SendResult.UNREACHABLE
        except TelegramBadRequest as error:
            logger.warning("Сообщение в чат %s отклонено: %s", chat_id, error)
            if "chat not found" in str(error).lower():
                return SendResult.UNREACHABLE
            break
        except (TelegramAPIError, OSError) as error:
            logger.warning("Не удалось отправить сообщение в чат %s: %s", chat_id, error)
            break
        except Exception:
            logger.exception("Неожиданная ошибка отправки в чат %s", chat_id)
            break
    return SendResult.FAILED


def split_blocks(
    blocks: list[str], separator: str = "\n", limit: int = MESSAGE_LIMIT
) -> list[str]:
    messages: list[str] = []
    current = ""
    for block in blocks:
        while len(block) > limit:
            cut = block.rfind("\n", 0, limit)
            cut = cut if cut > 0 else limit
            if current:
                messages.append(current)
                current = ""
            messages.append(block[:cut])
            block = block[cut:].lstrip("\n")
        candidate = f"{current}{separator}{block}" if current else block
        if len(candidate) > limit:
            messages.append(current)
            current = block
        else:
            current = candidate
    if current:
        messages.append(current)
    return messages


def split_by_days(
    header: str, days: list[list[str]], day_separator: str, limit: int = REPORT_LIMIT
) -> list[str]:
    days = [list(day) for day in days]
    days[0][0] = f"{header}\n\n{days[0][0]}"
    messages: list[str] = []
    current = ""
    for day in days:
        text = "\n\n".join(day)
        joined = f"{current}\n\n{day_separator}\n\n{text}"
        if current and len(joined) <= limit:
            current = joined
            continue
        if current:
            messages.append(current)
        *full, current = split_blocks(day, "\n\n", limit)
        messages.extend(full)
    messages.append(current)
    return messages


async def notify_admins(bot: Bot, admin_ids: Iterable[int], text: str, **kwargs) -> SendResult:
    """Рассылает сообщение каждому админу; сбой одного не мешает остальным.

    SENT — если дошло хотя бы одному; UNREACHABLE — если все недоступны."""
    results = []
    for admin_id in admin_ids:
        try:
            results.append(await safe_send(bot, admin_id, text, **kwargs))
        except Exception:
            logger.exception("Не удалось отправить сообщение админу %s", admin_id)
            results.append(SendResult.FAILED)
    if SendResult.SENT in results:
        return SendResult.SENT
    if results and all(r is SendResult.UNREACHABLE for r in results):
        return SendResult.UNREACHABLE
    return SendResult.FAILED


async def send_sequence(
    bot: Bot, chat_id: int, messages: list[str], reply_markup=None
) -> bool:
    for index, text in enumerate(messages):
        markup = reply_markup if index == len(messages) - 1 else None
        if await safe_send(bot, chat_id, text, reply_markup=markup) is not SendResult.SENT:
            logger.error(
                "Отчёт в чат %s отправлен не полностью: часть %d из %d",
                chat_id, index + 1, len(messages),
            )
            return False
    return True


def client_line(booking: Booking) -> str:
    username = f"@{booking.username}" if booking.username else "без username"
    return (
        f"{booking.first_name} ({username}, ID: {booking.user_id}), "
        f"тел. {booking.phone}, мест: {booking.passengers_count}"
    )
