import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent

load_dotenv(BASE_DIR / ".env")

DB_PATH = BASE_DIR / (os.getenv("DB_PATH") or "visarun.db")


@dataclass(frozen=True)
class Config:
    bot_token: str
    admin_ids: tuple[int, ...]
    admin_username: str
    google_credentials_path: str = ""
    google_sheet_id: str = ""


_ADMIN_ID_RE = re.compile(r"(?<![\w@])[1-9][0-9]*(?!\w)")


def parse_admin_ids(raw: str) -> tuple[int, ...]:
    """'123, 456' / '123 @name' -> (123, 456). Всё, кроме самостоятельных чисел, отбрасывается."""
    ids: dict[int, None] = {}
    for part in re.split(r"[,;]", raw):
        match = _ADMIN_ID_RE.search(part)
        if match:
            ids[int(match.group())] = None
    return tuple(ids)


def load_config() -> Config:
    token = os.getenv("BOT_TOKEN", "").strip()
    admin_ids = parse_admin_ids(os.getenv("ADMIN_ID") or os.getenv("ADMIN_IDS") or "")
    username = os.getenv("ADMIN_USERNAME", "").strip().lstrip("@")

    errors = []
    if not token:
        errors.append("BOT_TOKEN — токен от @BotFather")
    if not admin_ids:
        errors.append("ADMIN_ID — Telegram ID администратора (или несколько через запятую)")
    if not re.fullmatch(r"[A-Za-z0-9_]{4,32}", username):
        errors.append("ADMIN_USERNAME — юзернейм администратора без @")
    if errors:
        raise SystemExit("Заполните в файле .env:\n  - " + "\n  - ".join(errors))

    credentials = os.getenv("GOOGLE_CREDENTIALS_PATH", "").strip()
    if credentials:
        credentials = str(BASE_DIR / Path(credentials).expanduser())

    return Config(
        bot_token=token,
        admin_ids=admin_ids,
        admin_username=username,
        google_credentials_path=credentials,
        google_sheet_id=os.getenv("GOOGLE_SHEET_ID", "").strip(),
    )
