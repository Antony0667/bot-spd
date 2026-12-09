import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation

from config import DB_PATH, Config, load_config
from database import Database
from handlers import get_main_router
from handlers.errors import on_error
from middlewares import ThrottlingMiddleware
from services.commands import set_commands
from services.monitor import Monitor
from services.schedule_autofill import ensure_two_months_schedule
from services.scheduler import create_scheduler
from services.sheets import SheetsSync


def create_dispatcher(
    db: Database, config: Config, monitor: Monitor, sheets: SheetsSync
) -> Dispatcher:
    dp = Dispatcher(
        storage=MemoryStorage(), events_isolation=SimpleEventIsolation(), disable_fsm=True
    )
    dp.update.outer_middleware(ThrottlingMiddleware())
    dp.update.outer_middleware(dp.fsm)
    dp.errors.register(on_error)
    dp["db"] = db
    dp["config"] = config
    dp["monitor"] = monitor
    dp["sheets"] = sheets
    dp.include_router(get_main_router(config.admin_ids))
    return dp


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    config = load_config()

    db = Database(DB_PATH)
    await db.init()
    await ensure_two_months_schedule(db)

    bot = Bot(token=config.bot_token)
    monitor = Monitor(bot, db, config)
    sheets = SheetsSync(bot, db, config, monitor)
    dp = create_dispatcher(db, config, monitor, sheets)
    scheduler = create_scheduler(monitor, db, sheets)
    try:
        await set_commands(bot, config.admin_ids)
        await bot.delete_webhook()
        sheets.start()
        scheduler.start()
        await dp.start_polling(bot)
    finally:
        if scheduler.running:
            scheduler.shutdown(wait=False)
        await sheets.stop()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
