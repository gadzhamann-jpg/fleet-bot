"""Manager side of the driver bot: invite drivers, settings, open requests."""
import secrets
from html import escape as e

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select

from .. import config
from ..alerts import recipients
from ..db import Session
from ..keyboards import CANCEL_ROW, NOT_MENU, ikb
from ..models import Driver, Fleet, Remind, Role, User
from ..services import current_rental, list_cars, open_issues, pending_claims
from .driver_requests import send_claim, send_issue

router = Router(name="driver_access")

REMIND = {Remind.DAY: "у день оплати", Remind.EVE: "напередодні", Remind.OFF: "вимкнено"}


async def driver_users(s, driver_id: int) -> list[User]:
    return list((await s.execute(select(User).where(
        User.driver_id == driver_id, User.role == Role.DRIVER, User.active.is_(True)))).scalars())


async def accept_driver_invite(m: Message, fleet_id: int, code: str):
    from .driver_view import DRIVER_MENU, home_text, welcome_text
    async with Session() as s:
        d = (await s.execute(select(Driver).where(
            Driver.fleet_id == fleet_id, Driver.invite_code == code))).scalars().first() if code else None
        if not d:
            return await m.answer("Посилання недійсне або вже використане. Попросіть нове у менеджера.")
        d.invite_code = None  # one-time
        for u in (await s.execute(select(User).where(
                User.tg_id == m.from_user.id, User.fleet_id == fleet_id, User.role == Role.DRIVER))).scalars():
            u.active = False  # one Telegram account = one driver
        s.add(User(fleet_id=fleet_id, tg_id=m.from_user.id, name=m.from_user.full_name[:120],
                   role=Role.DRIVER, driver_id=d.id))
        await s.commit()
    await m.answer(welcome_text(d.name), reply_markup=DRIVER_MENU)
    await m.answer(await home_text(d.id, fleet_id))
    for uid in await recipients(fleet_id):
        try:
            await m.bot.send_message(uid, f"🔗 Водій <b>{e(d.name)}</b> підключився до бота "
                                          f"({e(m.from_user.full_name)}).")
        except Exception:
            pass


# ---- overview and settings ----

async def overview(fleet_id: int):
    async with Session() as s:
        fleet = await s.get(Fleet, fleet_id)
        drivers = {r.driver_id: r.driver for car in await list_cars(s, fleet_id) if (r := current_rental(car))}
        linked = {u.driver_id for u in (await s.execute(select(User).where(
            User.fleet_id == fleet_id, User.role == Role.DRIVER, User.active.is_(True)))).scalars()}
        claims = await pending_claims(s, fleet_id)
        issues = await open_issues(s, fleet_id)
    n = sum(1 for i in drivers if i in linked)
    remind = REMIND[fleet.driver_remind]
    if fleet.driver_remind != Remind.OFF:
        remind += f" о {config.ALERT_HOUR}:00"
    text = ("🤖 <b>Бот для водіїв</b>\n\n"
            f"Підключено водіїв: {n} з {len(drivers)}\n"
            f"Показувати борг: {'так' if fleet.driver_show_debt else 'ні'}\n"
            f"Нагадування: {remind}\n"
            f"Картка для оплати: {e(fleet.driver_card) if fleet.driver_card else 'не вказана'}")
    rows = []
    if claims:
        rows.append([(f"💰 Підтвердити оплати ({len(claims)})", "dr_claims")])
    if issues:
        rows.append([(f"🛠 Проблеми з авто ({len(issues)})", "dr_issues")])
    rows += [[("👥 Водії та запрошення", "dr_list")],
             [("🙈 Сховати борг" if fleet.driver_show_debt else "👁 Показувати борг", "dr_debt")],
             [("🔔 Коли нагадувати", "dr_rem"), ("💳 Картка", "dr_card")]]
    return text, ikb(rows)


@router.callback_query(F.data == "dr_home")
async def home(c: CallbackQuery, state: FSMContext, fleet_id: int):
    await c.answer()
    await state.clear()
    text, kb = await overview(fleet_id)
    await c.message.edit_text(text, reply_markup=kb)


@router.callback_query(F.data == "dr_debt")
async def toggle_debt(c: CallbackQuery, fleet_id: int):
    async with Session() as s:
        fleet = await s.get(Fleet, fleet_id)
        fleet.driver_show_debt = not fleet.driver_show_debt
        await s.commit()
    await c.answer("Збережено")
    text, kb = await overview(fleet_id)
    await c.message.edit_text(text, reply_markup=kb)


@router.callback_query(F.data == "dr_rem")
async def ask_remind(c: CallbackQuery):
    await c.answer()
    await c.message.edit_text("🔔 Коли нагадувати водіям про оплату?", reply_markup=ikb(
        [[(v.capitalize() if k != Remind.OFF else "Не нагадувати", f"dr_setrem:{k}")] for k, v in REMIND.items()]
        + [[("⬅️ Назад", "dr_home")]]))


@router.callback_query(F.data.startswith("dr_setrem:"))
async def set_remind(c: CallbackQuery, fleet_id: int):
    async with Session() as s:
        fleet = await s.get(Fleet, fleet_id)
        fleet.driver_remind = Remind(c.data.split(":")[1])
        await s.commit()
    await c.answer("Збережено")
    text, kb = await overview(fleet_id)
    await c.message.edit_text(text, reply_markup=kb)


class CardFlow(StatesGroup):
    number = State()


@router.callback_query(F.data == "dr_card")
async def ask_card(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(CardFlow.number)
    await c.message.answer("💳 Напишіть номер картки, яку бачитимуть водії (можна з ім'ям отримувача).\n"
                           "Щоб прибрати картку, надішліть <code>-</code>", reply_markup=ikb([CANCEL_ROW]))


@router.message(CardFlow.number, F.text, NOT_MENU)
async def set_card(m: Message, state: FSMContext, fleet_id: int):
    await state.clear()
    raw = m.text.strip()
    async with Session() as s:
        fleet = await s.get(Fleet, fleet_id)
        fleet.driver_card = None if raw == "-" else raw[:200]
        await s.commit()
    text, kb = await overview(fleet_id)
    await m.answer("✅ Збережено.\n\n" + text, reply_markup=kb)


@router.callback_query(F.data == "dr_claims")
async def show_claims(c: CallbackQuery, bot: Bot, fleet_id: int):
    await c.answer()
    async with Session() as s:
        claims = await pending_claims(s, fleet_id)
    for cl in claims[:10]:
        await send_claim(bot, cl.id, to=c.from_user.id)


@router.callback_query(F.data == "dr_issues")
async def show_issues(c: CallbackQuery, bot: Bot, fleet_id: int):
    await c.answer()
    async with Session() as s:
        issues = await open_issues(s, fleet_id)
    for x in issues[:10]:
        await send_issue(bot, x.id, to=c.from_user.id)


# ---- drivers ----

@router.callback_query(F.data == "dr_list")
async def drivers_list(c: CallbackQuery, fleet_id: int):
    await c.answer()
    rows = []
    async with Session() as s:
        for car in await list_cars(s, fleet_id):
            if r := current_rental(car):
                mark = "✅" if await driver_users(s, r.driver_id) else "▫️"
                rows.append([(f"{mark} {r.driver.name} · {car.model}", f"dr_acc:{r.driver_id}")])
    await c.message.edit_text("👥 <b>Водії</b>\n✅ — вже в боті. Оберіть, кого запросити:",
                              reply_markup=ikb(rows + [[("⬅️ Назад", "dr_home")]]))


async def access_text(driver_id: int):
    async with Session() as s:
        d = await s.get(Driver, driver_id)
        users = await driver_users(s, driver_id)
    lines = [f"🤖 <b>Доступ водія {e(d.name)}</b>\n"]
    if users:
        lines.append("Підключено:")
        lines += [f"• {e(u.name or '—')}" for u in users]
    else:
        lines.append("Ще не підключений.")
    lines.append("\nВодій бачить лише своє авто й свої оплати. Оплата зараховується тільки після вашого підтвердження.")
    rows = [[("📨 Посилання-запрошення", f"dr_link:{driver_id}")],
            [("👁 Що бачить водій", f"dr_look:{driver_id}")]]
    rows += [[(f"🚫 Забрати доступ: {u.name or u.tg_id}", f"dr_off:{u.id}")] for u in users]
    rows.append([("⬅️ Усі водії", "dr_list")])
    return "\n".join(lines), ikb(rows)


@router.callback_query(F.data.startswith("dr_acc:"))
async def access_menu(c: CallbackQuery):
    await c.answer()
    text, kb = await access_text(int(c.data.split(":")[1]))
    await c.message.edit_text(text, reply_markup=kb)


@router.callback_query(F.data.startswith("dr_look:"))
async def preview(c: CallbackQuery, fleet_id: int):
    from .driver_view import home_text
    await c.answer()
    await c.message.answer("👁 <i>Так це бачить водій:</i>\n\n" + await home_text(int(c.data.split(":")[1]), fleet_id))


@router.callback_query(F.data.startswith("dr_link:"))
async def make_link(c: CallbackQuery, bot: Bot):
    code = secrets.token_urlsafe(9).replace("-", "x").replace("_", "y")
    async with Session() as s:
        d = await s.get(Driver, int(c.data.split(":")[1]))
        d.invite_code = code
        await s.commit()
    me = await bot.get_me()
    await c.answer()
    await c.message.answer(f"📨 Перешліть наступне повідомлення водію <b>{e(d.name)}</b>.\n"
                           "<i>Посилання одноразове. Нове посилання скасовує попереднє.</i>")
    await c.message.answer("Вітаю! Це бот для водіїв нашого автопарку: дата оплати, повідомлення про оплату "
                           "і про проблеми з авто. Натисніть посилання, потім «Почати»:\n\n"
                           f"https://t.me/{me.username}?start=drv_{code}")


@router.callback_query(F.data.startswith("dr_off:"))
async def revoke(c: CallbackQuery):
    async with Session() as s:
        u = await s.get(User, int(c.data.split(":")[1]))
        u.active = False
        await s.commit()
    await c.answer("Доступ забрано")
    text, kb = await access_text(u.driver_id)
    await c.message.edit_text(text, reply_markup=kb)
