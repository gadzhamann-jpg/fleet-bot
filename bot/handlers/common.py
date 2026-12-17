import datetime as dt
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, F, Router
from aiogram.filters import Command, CommandStart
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
    """Only admins (ADMIN_IDS) and users with role owner/manager may use the bot.
    Everyone may use /myid and /start to learn their Telegram id."""

    def __init__(self, fleet_id: int):
        self.fleet_id = fleet_id

    async def __call__(self, handler: Callable[[TelegramObject, dict], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        user = data.get("event_from_user")
        data["fleet_id"] = self.fleet_id
        if user is None:
            return
        allowed = user.id in config.ADMIN_IDS
        if not allowed:
            async with Session() as s:
                u = (await s.execute(select(User).where(
                    User.tg_id == user.id, User.active.is_(True),
                    User.role.in_([Role.OWNER, Role.MANAGER])))).scalars().first()
                allowed = u is not None
        data["is_admin"] = allowed
        if allowed:
            return await handler(event, data)
        if isinstance(event, Message) and event.text and event.text.split()[0] in ("/start", "/myid"):
            return await event.answer(
                f"Вітаю! Ваш Telegram ID: <code>{user.id}</code>\n"
                "Доступу до автопарку поки немає. Передайте цей номер адміністратору.")
        if isinstance(event, Message):
            return await event.answer(f"⛔️ Немає доступу. Ваш ID: <code>{user.id}</code>")
        if isinstance(event, CallbackQuery):
            return await event.answer("Немає доступу", show_alert=True)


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
        "/addcar — додати нове авто\n"
        "/import — завантажити дані з Google-таблиці (CSV або XLSX)\n"
        "/adduser — дати доступ помічнику\n"
        "/rate — курс долара (для окупності)\n"
        "/myid — мій Telegram ID\n"
        "/help — інструкція",
        reply_markup=ikb([[("➕ Додати авто", "addcar")]]),
    )
