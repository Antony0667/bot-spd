import time
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Update

THROTTLE_INTERVAL = 0.7
_PRUNE_AT = 10_000


class ThrottlingMiddleware(BaseMiddleware):
    def __init__(
        self,
        interval: float = THROTTLE_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.interval = interval
        self._clock = clock
        self._accepted: dict[int, float] = {}

    async def __call__(
        self,
        handler: Callable[[Update, dict[str, Any]], Awaitable[Any]],
        event: Update,
        data: dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        if user is None or not (event.message or event.callback_query):
            return await handler(event, data)

        now = self._clock()
        last = self._accepted.get(user.id)
        if last is not None and now - last < self.interval:
            if event.callback_query:
                try:
                    await event.callback_query.answer()
                except TelegramAPIError:
                    pass
            return None

        if len(self._accepted) >= _PRUNE_AT:
            self._accepted = {
                key: value for key, value in self._accepted.items()
                if now - value < self.interval
            }
        self._accepted[user.id] = now
        return await handler(event, data)
