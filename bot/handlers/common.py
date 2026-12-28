import datetime as dt
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, F, Router
from aiogram.filters import Command, CommandStart, Filter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message, TelegramObject
from sqlalchemy import select

from .. import config
from ..db import Session
from ..keyboards import BTN_MORE, MAIN_MENU, ikb
from ..models import Role, User
from ..texts import HELP

router = Router(name="common")


def today() -> dt.date:
    return dt.datetime.now(config.TZ).date()


class AccessMiddleware(BaseMiddleware):
    """Decides who is writing: manager (ADMIN_IDS or a manager user), investor (linked to one
    investor's cars) or driver. Sets data["role"], data["investor_id"] and data["driver_id"].
    Strangers can only learn their Telegram id or accept an invite link."""

    def __init__(self, fleet_id: int):
        self.fleet_id = fleet_id

    async def __call__(self, handler: Callable[[TelegramObject, dict], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        user = data.get("event_from_user")
        data["fleet_id"] = self.fleet_id
        if user is None:
            return
        role, linked_id = await resolve_role(user.id, self.fleet_id)
        data["role"] = role
        data["investor_id"] = linked_id if role == "investor" else None
        data["driver_id"] = linked_id if role == "driver" else None
        data["is_admin"] = role == "manager"
        text = event.text if isinstance(event, Message) else None
        if text and text.startswith("/start drv_"):
            if role in ("manager", "investor"):  # do not burn the one-time link
                return await event.answer(
                    "Це посилання для водія, а ваш акаунт уже має інший доступ до бота. "
                    "Перешліть посилання водію.")
            from .driver_access import accept_driver_invite
            return await accept_driver_invite(event, self.fleet_id, text.split("drv_", 1)[1].strip())
        if role:
            return await handler(event, data)
        if text and text.startswith("/start inv_"):
            from .invites import accept_invite
            return await accept_invite(event, self.fleet_id, text.split("inv_", 1)[1].strip())
        if text and text.split()[0] in ("/start", "/myid"):
            return await event.answer(
                f"Вітаю! Ваш Telegram ID: <code>{user.id}</code>\n"
                "Доступу до автопарку поки немає. Передайте цей номер адміністратору.")
        if isinstance(event, Message):
            return await event.answer(f"⛔️ Немає доступу. Ваш ID: <code>{user.id}</code>")
        if isinstance(event, CallbackQuery):
            return await event.answer("Немає доступу", show_alert=True)


async def resolve_role(tg_id: int, fleet_id: int) -> tuple[str | None, int | None]:
    if tg_id in config.ADMIN_IDS:
        return "manager", None
    async with Session() as s:
        users = (await s.execute(select(User).where(
            User.tg_id == tg_id, User.fleet_id == fleet_id, User.active.is_(True)))).scalars().all()
    for u in users:
        if u.role in (Role.OWNER, Role.MANAGER):
            return "manager", None
    for u in users:
        if u.role == Role.INVESTOR and u.investor_id:
            return "investor", u.investor_id
    for u in users:
        if u.role == Role.DRIVER and u.driver_id:
            return "driver", u.driver_id
    return None, None


class RoleFilter(Filter):
    def __init__(self, role: str):
        self.role = role

    async def __call__(self, event: TelegramObject, role: str | None = None) -> bool:
        return role == self.role


@router.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(f"Вітаю, {m.from_user.first_name}! Це бот обліку автопарку.\n\n{HELP}",
                   reply_markup=MAIN_MENU)


@router.message(Command("help"))
async def help_(m: Message):
    await m.answer(HELP, reply_markup=MAIN_MENU)


@router.message(Command("myid"))
async def myid(m: Message):
    await m.answer(f"Ваш Telegram ID: <code>{m.from_user.id}</code>")


@router.message(Command("cancel"))
@router.message(F.text.lower().in_({"скасувати", "відміна", "отмена"}))
async def cancel_msg(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Скасовано.", reply_markup=MAIN_MENU)


@router.callback_query(F.data == "cancel")
async def cancel_cb(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text("✖️ Скасовано.")
    await c.answer()


@router.message(F.text == BTN_MORE)
async def more(m: Message):
    await m.answer(
        "<b>Додатково</b>\n\n"
        "/site — сайт для роботи з комп'ютера\n"
        "/addcar — додати нове авто\n"
        "/import — завантажити дані з Google-таблиці (CSV або XLSX)\n"
        "/adduser — дати доступ помічнику\n"
        "/rate — курс долара (для окупності)\n"
        "/myid — мій Telegram ID\n"
        "/help — інструкція",
        reply_markup=ikb([[("🖥 Сайт", "site")], [("🤖 Бот для водіїв", "dr_home")], [("➕ Додати авто", "addcar")]]),
    )
