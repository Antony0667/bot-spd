from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

import texts
import timeutils
from database import Database
from keyboards import book_kb
from limits import VISA_REMINDER_DELAY
from services.sheets import SheetsSync
from states import BookingStates


async def set_reminder(
    message: Message, state: FSMContext, db: Database, sheets: SheetsSync
) -> None:
    if await state.get_state() == BookingStates.reminder.state:
        await state.clear()
    current = timeutils.now()
    booking = await db.latest_booking(message.from_user.id, current - VISA_REMINDER_DELAY)
    if booking is None:
        await message.answer(texts.REMINDER_NO_BOOKING, reply_markup=book_kb())
        return

    remind_at = booking.trip_datetime + VISA_REMINDER_DELAY
    if not await db.save_visa_reminder(booking.id, message.from_user.id, remind_at, current):
        await message.answer(texts.REMINDER_NO_BOOKING, reply_markup=book_kb())
        return
    sheets.request()
    await message.answer(texts.REMINDER_SET.format(
        trip=timeutils.format_datetime(booking.trip_datetime),
        dt=timeutils.format_datetime(remind_at),
    ))


def create_router() -> Router:
    router = Router(name="reminder")
    router.message.register(set_reminder, F.text.in_({texts.BTN_REMIND, texts.BTN_REMIND_OLD}))
    return router
