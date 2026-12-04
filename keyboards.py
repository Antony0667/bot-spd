from datetime import date, datetime

from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import texts
import timeutils
from database import Booking, Schedule


class MenuCallback(CallbackData, prefix="menu"):
    action: str


class DateCallback(CallbackData, prefix="date"):
    day: str


class TripCallback(CallbackData, prefix="trip"):
    schedule_id: int
    stamp: str


def trip_stamp(value: datetime) -> str:
    return value.strftime("%Y%m%d%H%M")


class CancelBookingCallback(CallbackData, prefix="drop"):
    booking_id: int
    schedule_id: int


class SkipPhoneCallback(CallbackData, prefix="skip"):
    schedule_id: int


class AdminCallback(CallbackData, prefix="admin"):
    action: str


class MonthCallback(CallbackData, prefix="month"):
    year: int
    month: int


class NotifyCallback(CallbackData, prefix="notify"):
    schedule_id: int


class DeleteTripCallback(CallbackData, prefix="remove"):
    schedule_id: int
    stamp: str


class CancelNotifyCallback(CallbackData, prefix="closed"):
    schedule_id: int
    stamp: str


def _column(buttons: list[tuple[str, CallbackData]]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for title, data in buttons:
        builder.button(text=title, callback_data=data)
    return builder.adjust(1).as_markup()


def _bottom_row() -> list[KeyboardButton]:
    return [KeyboardButton(text=texts.BTN_REMIND), KeyboardButton(text=texts.BTN_CANCEL)]


def bottom_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[_bottom_row()],
        resize_keyboard=True,
        is_persistent=True,
    )


def cancel_only_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=texts.BTN_CANCEL)]],
        resize_keyboard=True,
        is_persistent=True,
    )


def phone_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=texts.BTN_SEND_CONTACT, request_contact=True)],
            [KeyboardButton(text=texts.BTN_CANCEL)],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def book_kb() -> InlineKeyboardMarkup:
    return _column([(texts.BTN_CHOOSE_DATE, MenuCallback(action="book"))])


def main_menu_kb() -> InlineKeyboardMarkup:
    return _column([
        (texts.BTN_CHOOSE_DATE, MenuCallback(action="book")),
        (texts.BTN_CANCEL_TRIP, MenuCallback(action="unbook")),
        (texts.BTN_CONTACT_ADMIN, MenuCallback(action="contact")),
    ])


def skip_phone_kb(schedule_id: int) -> InlineKeyboardMarkup:
    return _column([(texts.BTN_SKIP_PHONE, SkipPhoneCallback(schedule_id=schedule_id))])


def dates_kb(days: list[date]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for day in days:
        value = timeutils.format_date(day)
        builder.button(text=value, callback_data=DateCallback(day=value))
    return builder.adjust(3).as_markup()


def trips_kb(trips: list[Schedule]) -> InlineKeyboardMarkup:
    return _column([
        (
            texts.TRIP_BUTTON.format(
                dt=timeutils.format_datetime(t.trip_datetime), free=t.free_seats
            ),
            TripCallback(schedule_id=t.id, stamp=trip_stamp(t.trip_datetime)),
        )
        for t in trips
    ])


def bookings_kb(bookings: list[Booking]) -> InlineKeyboardMarkup:
    return _column([
        (
            texts.CANCEL_BOOKING_BUTTON.format(
                dt=timeutils.format_datetime(b.trip_datetime), count=b.passengers_count
            ),
            CancelBookingCallback(booking_id=b.id, schedule_id=b.schedule_id),
        )
        for b in bookings
    ])


def admin_chat_kb(admin_username: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=texts.BTN_OPEN_ADMIN_CHAT, url=f"https://t.me/{admin_username}"
        )
    ]])


def admin_menu_kb() -> InlineKeyboardMarkup:
    return _column([
        (texts.BTN_ADMIN_SCHEDULE, AdminCallback(action="schedule")),
        (texts.BTN_ADMIN_ADDRESS, AdminCallback(action="address")),
        (texts.BTN_ADMIN_BOOKINGS, AdminCallback(action="bookings")),
        (texts.BTN_ADMIN_DELETE, AdminCallback(action="delete")),
    ])


def months_kb(months: list[tuple[int, int]]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for year, month in months:
        builder.button(
            text=timeutils.format_month(year, month),
            callback_data=MonthCallback(year=year, month=month),
        )
    return builder.adjust(2).as_markup()


def back_to_months_kb() -> InlineKeyboardMarkup:
    return _column([(texts.BTN_BACK_TO_MONTHS, AdminCallback(action="bookings"))])


def notify_kb(schedule_id: int) -> InlineKeyboardMarkup:
    return _column([(texts.BTN_NOTIFY_CLIENTS, NotifyCallback(schedule_id=schedule_id))])


def delete_trip_kb(schedule_id: int, trip: datetime) -> InlineKeyboardMarkup:
    return _column([
        (
            texts.BTN_DELETE_CONFIRM,
            DeleteTripCallback(schedule_id=schedule_id, stamp=trip_stamp(trip)),
        ),
        (texts.BTN_DELETE_ABORT, AdminCallback(action="delete_abort")),
    ])


def cancel_notify_kb(schedule_id: int, trip: datetime) -> InlineKeyboardMarkup:
    return _column([(
        texts.BTN_NOTIFY_CANCELLED,
        CancelNotifyCallback(schedule_id=schedule_id, stamp=trip_stamp(trip)),
    )])
