import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "visarun.db"

load_dotenv(BASE_DIR / ".env")


@dataclass(frozen=True)
class Config:
    bot_token: str
    admin_id: int
    admin_username: str
    google_credentials_path: str = ""
    google_sheet_id: str = ""


def load_config() -> Config:
    token = os.getenv("BOT_TOKEN", "").strip()
    admin_id = os.getenv("ADMIN_ID", "").strip()
    username = os.getenv("ADMIN_USERNAME", "").strip().lstrip("@")

    errors = []
    if not token:
        errors.append("BOT_TOKEN — токен от @BotFather")
    if not re.fullmatch(r"[1-9][0-9]*", admin_id):
        errors.append("ADMIN_ID — числовой Telegram ID администратора")
    if not re.fullmatch(r"[A-Za-z0-9_]{4,32}", username):
        errors.append("ADMIN_USERNAME — юзернейм администратора без @")
    if errors:
        raise SystemExit("Заполните в файле .env:\n  - " + "\n  - ".join(errors))

    credentials = os.getenv("GOOGLE_CREDENTIALS_PATH", "").strip()
    if credentials:
        credentials = str(BASE_DIR / Path(credentials).expanduser())

    return Config(
        bot_token=token,
        admin_id=int(admin_id),
        admin_username=username,
        google_credentials_path=credentials,
        google_sheet_id=os.getenv("GOOGLE_SHEET_ID", "").strip(),
    )
