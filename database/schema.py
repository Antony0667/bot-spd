DEFAULT_PICKUP_ADDRESS = "Нови-Сад, парковка у ЖД вокзала"
DEFAULT_PRICE = 2200

VISA_REMINDERS_TABLE = """
CREATE TABLE IF NOT EXISTS visa_reminders (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    booking_id INTEGER UNIQUE REFERENCES bookings (id) ON DELETE CASCADE,
    remind_at  TEXT    NOT NULL,
    is_sent    INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT    NOT NULL
)
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schedules (
    id            INTEGER PRIMARY KEY,
    trip_datetime TEXT    NOT NULL UNIQUE,
    cars_count    INTEGER NOT NULL CHECK (cars_count >= 0),
    seats_per_car INTEGER NOT NULL CHECK (seats_per_car >= 1),
    total_seats   INTEGER NOT NULL,
    price          INTEGER,
    pickup_address TEXT
);

CREATE TABLE IF NOT EXISTS cancelled_trips (
    trip_datetime TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS bookings (
    id               INTEGER PRIMARY KEY,
    user_id          INTEGER NOT NULL,
    username         TEXT,
    first_name       TEXT    NOT NULL,
    phone            TEXT    NOT NULL,
    schedule_id      INTEGER NOT NULL REFERENCES schedules (id) ON DELETE CASCADE,
    passengers_count INTEGER NOT NULL CHECK (passengers_count BETWEEN 1 AND 10),
    reminded_24h     INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT    NOT NULL,
    price_per_seat   INTEGER,
    UNIQUE (user_id, schedule_id)
);

CREATE INDEX IF NOT EXISTS idx_bookings_schedule ON bookings (schedule_id);

CREATE TABLE IF NOT EXISTS overbooking_alerts (
    schedule_id INTEGER PRIMARY KEY REFERENCES schedules (id) ON DELETE CASCADE,
    signature   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS overbooking_notices (
    booking_id INTEGER PRIMARY KEY REFERENCES bookings (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sheet_rows (
    position         INTEGER PRIMARY KEY,
    schedule_id      INTEGER NOT NULL,
    trip_datetime    TEXT    NOT NULL,
    price            INTEGER NOT NULL,
    price_override   INTEGER,
    address          TEXT    NOT NULL,
    address_override TEXT,
    cars             INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sheet_bookings (
    booking_id INTEGER PRIMARY KEY REFERENCES bookings (id) ON DELETE CASCADE,
    sheet_key  TEXT NOT NULL,
    trip_date  TEXT NOT NULL,
    trip_time  TEXT NOT NULL,
    user_id    TEXT NOT NULL
);
"""
