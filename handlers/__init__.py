from collections.abc import Sequence

from aiogram import F, Router
from aiogram.enums import ChatType

from . import admin, booking, cancel, cancellation, contact, fallback, reminder, start


def get_main_router(admin_ids: Sequence[int]) -> Router:
    router = Router(name="main")
    router.message.filter(F.chat.type == ChatType.PRIVATE)
    router.include_routers(
        start.create_router(),
        cancel.create_router(),
        reminder.create_router(),
        admin.create_router(admin_ids),
        booking.create_router(),
        cancellation.create_router(),
        contact.create_router(),
        fallback.create_router(),
    )
    return router
