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
from .models import Fleet, Meta, Remind, Role, User
from .services import debtors, driver_rentals, insurance_alerts, open_issues, pending_claims, rent_status
from .texts import fmt_date, _debt_line

log = logging.getLogger(__name__)
router = Router(name="alerts")


async def build_digest(fleet_id: int, today: dt.date) -> str | None:
    async with Session() as s:
        ins = await insurance_alerts(s, fleet_id, today, config.INSURANCE_WARN_DAYS)
        debts = [r for r in await debtors(s, fleet_id, today) if r.level == "red"]
        claims = await pending_claims(s, fleet_id)
        issues = await open_issues(s, fleet_id)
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
    if claims or issues:
        parts.append("\n🤖 <b>Від водіїв</b>")
        if claims:
            parts.append(f"• оплат чекають підтвердження: {len(claims)}")
        if issues:
            parts.append(f"• невирішених проблем з авто: {len(issues)}")
        parts.append("Відкрити: ⚙️ Ще → 🤖 Бот для водіїв")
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


async def send_monthly_reports(bot: Bot, fleet_id: int, month: str) -> int:
    """Send every linked investor their report for `month`. Returns how many were sent."""
    from .handlers.investor_view import month_report
    sent = 0
    async with Session() as s:
        users = (await s.execute(select(User).where(
            User.fleet_id == fleet_id, User.active.is_(True), User.role == Role.INVESTOR,
            User.investor_id.is_not(None)))).scalars().all()
    for u in users:
        try:
            text = await month_report(u.investor_id, month)
            await bot.send_message(u.tg_id, "📅 Звіт за минулий місяць\n\n" + text)
            sent += 1
        except Exception as ex:
            log.warning("monthly report to %s failed: %s", u.tg_id, ex)
    return sent


async def monthly_reports_loop(bot: Bot, fleet_id: int):
    """On the 1st of each month at ALERT_HOUR send investors last month's report
    (turn off with INVESTOR_MONTHLY_REPORT=0). Remembered in the meta table so a restart
    does not send twice."""
    from .util import shift_month
    while True:
        try:
            now = dt.datetime.now(config.TZ)
            if config.INVESTOR_MONTHLY_REPORT and now.day == 1 and now.hour >= config.ALERT_HOUR:
                month = shift_month(now.strftime("%Y-%m"), -1)
                key = f"investor_report_{month}"
                async with Session() as s:
                    done = await s.get(Meta, key)
                    if not done:
                        s.add(Meta(key=key, value="sending"))
                        await s.commit()
                if not done:
                    n = await send_monthly_reports(bot, fleet_id, month)
                    log.info("Monthly investor reports for %s sent: %s", month, n)
        except Exception:
            log.exception("monthly report loop error")
        await asyncio.sleep(300)


OVERDUE_REMIND_DAYS = (2, 5, 8, 11, 14)  # then the manager deals with it


async def send_driver_reminders(bot: Bot, fleet_id: int, today: dt.date) -> int:
    """Remind linked drivers about the rent: on the payment day (or the day before, see
    Fleet.driver_remind) and a few times after it if nothing is recorded."""
    from .handlers.driver_view import PAY_KB, reminder_text
    out = []
    async with Session() as s:
        fleet = await s.get(Fleet, fleet_id)
        if fleet.driver_remind == Remind.OFF:
            return 0
        users = (await s.execute(select(User).where(
            User.fleet_id == fleet_id, User.active.is_(True), User.role == Role.DRIVER,
            User.driver_id.is_not(None)))).scalars().all()
        for u in users:
            if await pending_claims(s, fleet_id, u.driver_id):
                continue  # says it is paid, waiting for the manager
            for r in await driver_rentals(s, u.driver_id):
                st = await rent_status(s, r, today)
                if st.due is None:
                    continue
                first = -1 if fleet.driver_remind == Remind.EVE else 0
                if st.overdue_days == first or st.overdue_days in OVERDUE_REMIND_DAYS:
                    out.append((u.tg_id, reminder_text(st, fleet)))
    sent = 0
    for tg_id, text in out:
        try:
            await bot.send_message(tg_id, text, reply_markup=PAY_KB)
            sent += 1
        except Exception as ex:
            log.warning("driver reminder to %s failed: %s", tg_id, ex)
    return sent


async def driver_reminders_loop(bot: Bot, fleet_id: int):
    """Once a day from ALERT_HOUR; remembered in the meta table so a restart does not send twice."""
    while True:
        try:
            now = dt.datetime.now(config.TZ)
            if config.ALERT_HOUR <= now.hour < 21:
                key = f"driver_reminders_{now.date()}"
                async with Session() as s:
                    done = await s.get(Meta, key)
                    if not done:
                        s.add(Meta(key=key, value="sent"))
                        await s.commit()
                if not done:
                    n = await send_driver_reminders(bot, fleet_id, now.date())
                    log.info("Driver reminders sent: %s", n)
        except Exception:
            log.exception("driver reminders loop error")
        await asyncio.sleep(300)
