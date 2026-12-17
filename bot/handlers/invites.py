"""Giving an investor access to the bot: one-time invite link or their Telegram ID."""
import secrets
from html import escape as e

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select

from .. import config
from ..db import Session
from ..keyboards import CANCEL_ROW, ikb
from ..models import Investor, Role, User

router = Router(name="invites")  # manager side


async def investor_users(s, investor_id: int) -> list[User]:
    return list((await s.execute(select(User).where(
        User.investor_id == investor_id, User.role == Role.INVESTOR, User.active.is_(True)))).scalars())


async def link_user(fleet_id: int, investor_id: int, tg_id: int, name: str | None) -> bool:
    """Returns False if this Telegram account is already linked to this investor."""
    async with Session() as s:
        existing = (await s.execute(select(User).where(
            User.tg_id == tg_id, User.fleet_id == fleet_id, User.role == Role.INVESTOR))).scalars().all()
        for u in existing:
            if u.investor_id == investor_id and u.active:
                return False
            u.active = False  # one Telegram account = one investor
        s.add(User(fleet_id=fleet_id, tg_id=tg_id, name=name, role=Role.INVESTOR,
                   investor_id=investor_id))
        await s.commit()
    return True


async def accept_invite(m: Message, fleet_id: int, code: str):
    from .investor_view import INVESTOR_MENU, welcome_text
    async with Session() as s:
        inv = (await s.execute(select(Investor).where(
            Investor.fleet_id == fleet_id, Investor.invite_code == code))).scalars().first()
        if not inv or not code:
            return await m.answer("Посилання недійсне або вже використане. Попросіть нове у менеджера.")
        inv.invite_code = None  # one-time
        await s.commit()
    await link_user(fleet_id, inv.id, m.from_user.id, m.from_user.full_name)
    await m.answer(welcome_text(inv.name), reply_markup=INVESTOR_MENU)
    for admin in config.ADMIN_IDS:
        try:
            await m.bot.send_message(admin, f"🔗 Інвестор <b>{e(inv.name)}</b> підключився до бота "
                                            f"({e(m.from_user.full_name)}).")
        except Exception:
            pass


# ---- manager screens ----

async def access_text(investor_id: int) -> tuple[str, list]:
    async with Session() as s:
        inv = await s.get(Investor, investor_id)
        users = await investor_users(s, investor_id)
    lines = [f"🔗 <b>Доступ інвестора {e(inv.name)}</b>\n"]
    if users:
        lines.append("Вже бачать свої авто в боті:")
        lines += [f"• {e(u.name or '—')} (ID {u.tg_id})" for u in users]
    else:
        lines.append("Поки ніхто не підключений.")
    lines.append("\nІнвестор бачить <b>лише свої авто</b>: доходи, ремонти з чеками, "
                 "звіти, виплати й окупність. Змінити нічого не може.")
    rows = [[("📨 Посилання-запрошення", f"invlink:{investor_id}")],
            [("🆔 Додати за Telegram ID", f"invid:{investor_id}")]]
    rows += [[(f"🚫 Забрати доступ: {u.name or u.tg_id}", f"invoff:{u.id}")] for u in users]
    from .common import today
    rows.append([("⬅️ До звіту", f"inv:{investor_id}:{today():%Y-%m}")])
    return "\n".join(lines), rows


@router.callback_query(F.data.startswith("invacc:"))
async def access_menu(c: CallbackQuery):
    await c.answer()
    text, rows = await access_text(int(c.data.split(":")[1]))
    await c.message.edit_text(text, reply_markup=ikb(rows))


@router.callback_query(F.data.startswith("invlink:"))
async def make_link(c: CallbackQuery, bot: Bot):
    investor_id = int(c.data.split(":")[1])
    code = secrets.token_urlsafe(9).replace("-", "x").replace("_", "y")
    async with Session() as s:
        inv = await s.get(Investor, investor_id)
        inv.invite_code = code
        await s.commit()
    me = await bot.get_me()
    await c.answer()
    await c.message.answer(
        f"📨 Перешліть інвестору <b>{e(inv.name)}</b> це посилання. Він натисне його, "
        f"потім «Почати», і одразу побачить свої авто:\n\n"
        f"https://t.me/{me.username}?start=inv_{code}\n\n"
        "<i>Посилання одноразове. Нове посилання скасовує попереднє.</i>")


class LinkById(StatesGroup):
    tg_id = State()


@router.callback_query(F.data.startswith("invid:"))
async def ask_id(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(LinkById.tg_id)
    await state.update_data(investor_id=int(c.data.split(":")[1]))
    await c.message.answer("Хай інвестор напише боту /myid і надішле вам номер. "
                           "Вставте його сюди:", reply_markup=ikb([CANCEL_ROW]))


@router.message(LinkById.tg_id, F.text)
async def got_id(m: Message, state: FSMContext, fleet_id: int):
    raw = m.text.strip()
    if not raw.isdigit():
        return await m.answer("Потрібне число, напр. 123456789")
    d = await state.get_data()
    await state.clear()
    await link_user(fleet_id, d["investor_id"], int(raw), None)
    text, rows = await access_text(d["investor_id"])
    await m.answer("✅ Доступ надано. Хай інвестор натисне /start у боті.\n\n" + text, reply_markup=ikb(rows))


@router.callback_query(F.data.startswith("invoff:"))
async def revoke(c: CallbackQuery):
    async with Session() as s:
        u = await s.get(User, int(c.data.split(":")[1]))
        u.active = False
        investor_id = u.investor_id
        await s.commit()
    await c.answer("Доступ забрано")
    text, rows = await access_text(investor_id)
    await c.message.edit_text(text, reply_markup=ikb(rows))
