from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

import texts
import timeutils
from database import Database
from keyboards import CancelBookingCallback, MenuCallback, bookings_kb, cancel_only_kb
from services.sheets import SheetsSync


async def list_bookings(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    await callback.answer()
    await state.clear()
    bookings = await db.user_bookings(callback.from_user.id, timeutils.now())
    if not bookings:
        await callback.bot.send_message(callback.from_user.id, texts.NO_BOOKINGS)
        return
    await callback.bot.send_message(
        callback.from_user.id, texts.CHOOSE_BOOKING, reply_markup=bookings_kb(bookings)
    )


async def cancel_booking(
    callback: CallbackQuery, callback_data: CancelBookingCallback, db: Database,
    sheets: SheetsSync,
) -> None:
    cancelled = await db.cancel_booking(
        callback_data.booking_id, callback_data.schedule_id,
        callback.from_user.id, timeutils.now(),
    )
    if cancelled is None:
        await callback.answer(texts.BOOKING_NOT_FOUND, show_alert=True)
        return
    sheets.request()
    await callback.answer()
    booking, had_reminder = cancelled
    if had_reminder:
        text = texts.BOOKING_AND_REMINDER_CANCELLED
    else:
        text = texts.BOOKING_CANCELLED.format(
            dt=timeutils.format_datetime(booking.trip_datetime)
        )
    await callback.bot.send_message(callback.from_user.id, text, reply_markup=cancel_only_kb())


def create_router() -> Router:
    router = Router(name="cancellation")
    router.callback_query.register(list_bookings, MenuCallback.filter(F.action == "unbook"))
    router.callback_query.register(cancel_booking, CancelBookingCallback.filter())
    return router
