"""Daily reminders: insurance running out, overdue rent."""
import asyncio
import datetime as dt
import logging
from html import escape as e

from aiogram import Bot, Router
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy import select

from . import config
from .db import Session
from .models import Role, User
from .services import debtors, insurance_alerts
from .texts import fmt_date, _debt_line

log = logging.getLogger(__name__)
router = Router(name="alerts")


async def build_digest(fleet_id: int, today: dt.date) -> str | None:
    async with Session() as s:
        ins = await insurance_alerts(s, fleet_id, today, config.INSURANCE_WARN_DAYS)
        debts = [r for r in await debtors(s, fleet_id, today) if r.level == "red"]
    parts = []
    if ins:
        parts.append("🛡 <b>Страховка</b>")
        for car, left in ins:
            when = (f"закінчилась {fmt_date(car.insurance_until)} ❗️" if left < 0
                    else "закінчується СЬОГОДНІ ❗️" if left == 0
                    else f"до {fmt_date(car.insurance_until)} (лишилось {left} дн)")
            parts.append(f"• <b>{e(car.plate)}</b> {e(car.model)} — {when}")
    if debts:
        parts.append(f"\n🔴 <b>Прострочені оплати ({len(debts)})</b>")
        parts += [_debt_line(r) for r in debts]
    if not parts:
        return None
    return f"🔔 <b>Нагадування на {fmt_date(today)}</b>\n\n" + "\n".join(parts)


async def recipients(fleet_id: int) -> set[int]:
    ids = set(config.ADMIN_IDS)
    async with Session() as s:
        for u in (await s.execute(select(User).where(
                User.fleet_id == fleet_id, User.active.is_(True),
                User.role.in_([Role.OWNER, Role.MANAGER])))).scalars():
            ids.add(u.tg_id)
    return ids


async def alert_loop(bot: Bot, fleet_id: int):
    """Wake up every minute; once a day at ALERT_HOUR (Kyiv time) send the digest."""
    sent_on: dt.date | None = None
    while True:
        try:
            now = dt.datetime.now(config.TZ)
            if now.hour == config.ALERT_HOUR and sent_on != now.date():
                sent_on = now.date()
                text = await build_digest(fleet_id, now.date())
                if text:
                    for uid in await recipients(fleet_id):
                        try:
                            await bot.send_message(uid, text)
                        except Exception as ex:
                            log.warning("alert to %s failed: %s", uid, ex)
        except Exception:
            log.exception("alert loop error")
        await asyncio.sleep(60)


@router.message(Command("alerts"))
async def alerts_now(m: Message, fleet_id: int):
    text = await build_digest(fleet_id, dt.datetime.now(config.TZ).date())
    await m.answer(text or "✅ Нагадувань немає: страховки в порядку, прострочених оплат немає.")
