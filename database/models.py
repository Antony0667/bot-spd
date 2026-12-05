from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Schedule:
    id: int
    trip_datetime: datetime
    cars_count: int
    seats_per_car: int
    total_seats: int
    booked_seats: int
    price: int
    price_override: int | None
    address: str
    address_override: str | None

    @property
    def free_seats(self) -> int:
        return self.total_seats - self.booked_seats


@dataclass(frozen=True)
class Booking:
    id: int
    user_id: int
    username: str | None
    first_name: str
    phone: str
    schedule_id: int
    passengers_count: int
    trip_datetime: datetime
    price_per_seat: int
    address: str
    has_reminder: bool

    @property
    def total_price(self) -> int:
        return self.price_per_seat * self.passengers_count


@dataclass(frozen=True)
class SheetRow:
    """Строка листа расписания в том виде, в каком бот записал её в последний раз."""

    schedule_id: int
    trip_datetime: datetime
    price: int
    price_override: int | None
    address: str
    address_override: str | None
    cars: int


@dataclass(frozen=True)
class SheetEdit:
    """Правка админа в таблице. changes: trip, cars, price, address.

    None в price или address — вернуть общее значение.
    """

    base: SheetRow
    changes: dict


@dataclass(frozen=True)
class EditResult:
    edit: SheetEdit
    field: str
    status: str  # applied | conflict | busy | past
    bookings: tuple[Booking, ...] = ()
