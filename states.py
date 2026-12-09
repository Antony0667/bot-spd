from aiogram.fsm.state import State, StatesGroup


class BookingStates(StatesGroup):
    passengers = State()
    date = State()
    time = State()
    reminder = State()


class AdminStates(StatesGroup):
    trip_datetime = State()
    cars = State()
    seats = State()
    delete_datetime = State()
