from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

import texts
from config import Config
from database import Database
from keyboards import MenuCallback, admin_chat_kb
from services.notifier import SendResult, safe_send
from .common import reset_dialog


async def contact_admin(
    callback: CallbackQuery, state: FSMContext, config: Config, db: Database
) -> None:
    await callback.answer()
    await reset_dialog(callback, state, db)
    user = callback.from_user
    result = await safe_send(
        callback.bot,
        config.admin_id,
        texts.CONTACT_REQUEST.format(
            first_name=user.first_name,
            username=f"@{user.username}" if user.username else "без username",
            user_id=user.id,
        ),
    )
    await callback.bot.send_message(
        user.id,
        texts.CONTACT_SENT if result is SendResult.SENT else texts.CONTACT_FAILED,
        reply_markup=admin_chat_kb(config.admin_username),
    )


def create_router() -> Router:
    router = Router(name="contact")
    router.callback_query.register(contact_admin, MenuCallback.filter(F.action == "contact"))
    return router
