"""Общие ограничения для ввода через бота и через Google Таблицу."""

from datetime import timedelta

MAX_CARS = 50
MAX_SEATS = 60
MAX_ADDRESS = 500
MAX_PRICE = 1_000_000

VISA_REMINDER_DELAY = timedelta(days=20)
