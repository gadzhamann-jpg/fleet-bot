"""Entry point: python -m bot.main"""
import asyncio
import logging
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand
from sqlalchemy import func, select

from . import config
from .alerts import alert_loop, router as alerts_router
from .db import Session, init_db
from .fixes import apply_fixes
from .handlers import admin, cars, common, expenses, investors, payments
from .importer import import_sheet, read_rows
from .models import Car

SEED = Path(__file__).resolve().parent.parent / "data" / "uzhva_avto.csv"
log = logging.getLogger("fleet")


async def seed_if_empty(fleet_id: int):
    """First launch: load Andriy's sheet snapshot so the bot is useful from minute one."""
    if not SEED.exists():
        return
    async with Session() as s:
        n = (await s.execute(select(func.count(Car.id)).where(Car.fleet_id == fleet_id))).scalar()
        if n:
            return
        report = await import_sheet(s, fleet_id, read_rows(SEED.read_bytes(), SEED.name))
    log.info("Seeded database:\n%s", report.text())


async def prepare_db() -> int:
    fleet_id = await init_db()
    await seed_if_empty(fleet_id)
    await apply_fixes(Session, fleet_id)
    return fleet_id


def build_dispatcher(fleet_id: int) -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage())
    mw = common.AccessMiddleware(fleet_id)
    dp.message.outer_middleware(mw)
    dp.callback_query.outer_middleware(mw)
    # order matters: cars.router has the catch-all text search, so it goes last
    dp.include_routers(common.router, admin.router, alerts_router, payments.router,
                       expenses.router, investors.router, cars.router)
    return dp


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not config.BOT_TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set (Railway → Variables)")
    fleet_id = await prepare_db()
    bot = Bot(config.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    await bot.set_my_commands([
        BotCommand(command="start", description="Головне меню"),
        BotCommand(command="help", description="Інструкція"),
        BotCommand(command="alerts", description="Нагадування зараз"),
        BotCommand(command="addcar", description="Додати авто"),
        BotCommand(command="import", description="Імпорт з таблиці"),
        BotCommand(command="myid", description="Мій Telegram ID"),
        BotCommand(command="cancel", description="Скасувати дію"),
    ])
    if not config.ADMIN_IDS:
        log.warning("ADMIN_IDS is empty: nobody has access. Write /myid to the bot and set ADMIN_IDS.")
    dp = build_dispatcher(fleet_id)
    asyncio.create_task(alert_loop(bot, fleet_id))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
