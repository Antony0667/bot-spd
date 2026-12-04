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
