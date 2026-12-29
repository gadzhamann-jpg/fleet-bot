"""Manager side of the web panel: one-time link and code to sign in, sign out everywhere."""
import logging

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .. import config
from ..web import auth

log = logging.getLogger(__name__)
router = Router(name="site")


async def send_login(m: Message, fleet_id: int, tg_id: int, name: str):
    if not config.WEB_URL:
        return await m.answer("🖥 Сайт ще не увімкнено: у Railway немає адреси сайту "
                              "(Settings → Networking → Generate Domain, потім перезапустити сервіс).")
    token, code = await auth.create_login(fleet_id, tg_id, name)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🖥 Відкрити сайт", url=f"{config.WEB_URL}/enter?t={token}")],
        [InlineKeyboardButton(text="🚪 Вийти з сайту на всіх пристроях", callback_data="site_off")]])
    await m.answer(
        "🖥 <b>Вхід на сайт</b>\n\n"
        "Якщо Telegram відкрито на цьому ж пристрої, натисніть «Відкрити сайт».\n\n"
        f"На іншому комп'ютері відкрийте {config.WEB_URL} і введіть код:\n"
        f"<code>{code[:4]} {code[4:]}</code>\n\n"
        f"<i>Діє {auth.LOGIN_MINUTES} хвилин, один раз. Нікому не пересилайте: "
        "хто має код, той бачить усі дані.</i>", reply_markup=kb, disable_web_page_preview=True)


@router.message(Command("site"))
async def site_cmd(m: Message, fleet_id: int):
    await send_login(m, fleet_id, m.from_user.id, m.from_user.full_name)


@router.callback_query(F.data == "site")
async def site_cb(c: CallbackQuery, fleet_id: int):
    await c.answer()
    await send_login(c.message, fleet_id, c.from_user.id, c.from_user.full_name)


@router.callback_query(F.data == "site_off")
async def site_off(c: CallbackQuery):
    n = await auth.sign_out_everywhere(c.from_user.id)
    await c.answer(f"Готово. Закрито входів: {n}", show_alert=True)
