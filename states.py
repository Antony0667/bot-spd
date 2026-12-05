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
    address = State()
    delete_datetime = State()
    price_target = State()
    price_value = State()
