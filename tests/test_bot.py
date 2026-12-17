"""End-to-end tests: real dispatcher + real DB (SQLite), Telegram API replaced by a fake.
Run: python -m pytest -q"""
import datetime as dt
import os
import sys
from pathlib import Path

os.environ["DATABASE_URL"] = os.getenv("TEST_DATABASE_URL") or ("sqlite+aiosqlite:///" + str(Path(__file__).parent / "test.db"))
os.environ["ADMIN_IDS"] = "111"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from aiogram import Bot  # noqa: E402
from aiogram.client.session.base import BaseSession  # noqa: E402
from aiogram.methods import EditMessageText, SendMessage, SendPhoto, SetMyCommands  # noqa: E402
from aiogram.types import Chat, Message, Update, User as TgUser  # noqa: E402
from aiogram.types import CallbackQuery  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

DB = Path(__file__).parent / "test.db"
_DP = None


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.sent: list = []

    async def make_request(self, bot, method, timeout=None):
        self.sent.append(method)
        chat = Chat(id=getattr(method, "chat_id", 1) or 1, type="private")
        if isinstance(method, (SendMessage, EditMessageText, SendPhoto)):
            return Message(message_id=len(self.sent), date=dt.datetime.now(), chat=chat,
                           text=getattr(method, "text", None) or getattr(method, "caption", None),
                           reply_markup=getattr(method, "reply_markup", None))
        return True

    async def stream_content(self, *a, **k):
        yield b""

    async def close(self):
        pass

    def texts(self):
        return [getattr(m, "text", None) or "" for m in self.sent if isinstance(m, (SendMessage, EditMessageText))]

    def last_markup(self):
        for m in reversed(self.sent):
            if getattr(m, "reply_markup", None) is not None and hasattr(m.reply_markup, "inline_keyboard"):
                return m.reply_markup
        return None


class Harness:
    def __init__(self, dp, bot, uid=111):
        self.dp, self.bot, self.uid, self.n = dp, bot, uid, 0

    def _user(self):
        return TgUser(id=self.uid, is_bot=False, first_name="Андрій")

    def _msg(self, **kw):
        self.n += 1
        return Message(message_id=self.n, date=dt.datetime.now(),
                       chat=Chat(id=self.uid, type="private"), from_user=self._user(), **kw)

    async def text(self, t):
        self.n += 1
        await self.dp.feed_update(self.bot, Update(update_id=self.n, message=self._msg(text=t)))
        return self.bot.session.texts()[-1]

    async def click(self, data):
        self.n += 1
        cq = CallbackQuery(id=str(self.n), from_user=self._user(), chat_instance="x", data=data,
                           message=self._msg(text="prev"))
        await self.dp.feed_update(self.bot, Update(update_id=self.n, callback_query=cq))
        return self.bot.session.texts()[-1]

    async def photo(self, caption=None):
        from aiogram.types import PhotoSize
        self.n += 1
        ph = [PhotoSize(file_id="PHOTO123", file_unique_id="u", width=10, height=10)]
        await self.dp.feed_update(self.bot, Update(update_id=self.n, message=self._msg(photo=ph, caption=caption)))
        return self.bot.session.texts()[-1]

    def button(self, contains):
        mk = self.bot.session.last_markup()
        for row in mk.inline_keyboard:
            for b in row:
                if contains in b.text:
                    return b.callback_data
        raise AssertionError(f"no button {contains!r} in {[b.text for r in mk.inline_keyboard for b in r]}")


@pytest.fixture
async def h():
    from bot import db
    from bot.main import build_dispatcher, prepare_db
    from bot.models import Base
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    fleet_id = await prepare_db()
    global _DP
    if _DP is None:
        _DP = build_dispatcher(fleet_id)
    bot = Bot("123:ABC", session=FakeSession())
    yield Harness(_DP, bot)
    await db.engine.dispose()


async def test_seed_matches_sheet_totals(h):
    from bot.db import Session
    from bot.models import Car, Payment
    async with Session() as s:
        assert (await s.execute(select(func.count(Car.id)))).scalar() == 15
        total = (await s.execute(select(func.sum(Payment.amount)))).scalar()
    sheet_totals = [689294, 535650, 419600, 533000, 489700, 471000, 486000, 145550, 154050,
                    106050, 85700, 87850, 14000, 0, 0]
    assert total == sum(sheet_totals)


async def test_no_access_for_strangers(h):
    h.uid = 999
    t = await h.text("/start")
    assert "999" in t and "Доступу" in t


async def test_payment_flow(h):
    t = await h.text("💰 Оплата")
    assert "За яке авто" in t
    await h.text("4600")
    await h.click("amt:6000")
    await h.click("m:card")
    t = await h.click("d:0")
    assert "Оплату записано" in t and "6 000" in t and "картка" in t
    # undo
    t = await h.click(h.button("Скасувати"))
    assert "видалено" in t


async def test_quick_payment(h):
    t = await h.text("1725 5500")
    assert "KA 1725 MC" in t and "5 500" in t
    t = await h.click("d:1")
    assert "Оплату записано" in t


async def test_expense_with_receipt_photo(h):
    t = await h.photo("4600 2500 масло і фільтр")
    # car, amount, description, category guessed -> asks who pays
    assert "Хто платить" in t
    t = await h.click("ch:investor")
    assert "Витрату записано" in t and "2 500" in t and "ТО" in t and "чек" in t


async def test_expense_menu_flow(h):
    await h.text("🔧 Витрата")
    await h.text("2446")
    await h.click("cat:repair")
    await h.text("4000")
    await h.text("колодки")
    await h.click("skip")
    t = await h.click("ch:fleet")
    assert "Витрату записано" in t and "автопарк" in t


async def test_debtors_and_card(h):
    t = await h.text("🔴 Боржники")
    assert "Оплати на" in t or "Боржників немає" in t
    t = await h.text("4600")
    assert "KA 4600 TM" in t and "Клименчук" in t and "Окупність" in t


async def test_investor_statement_and_payout(h):
    from bot.db import Session
    from bot.handlers.common import today
    from bot.models import Investor
    from bot.services import statement
    t = await h.text("📊 Інвестори")
    assert "Выговская" in t
    async with Session() as s:
        inv = (await s.execute(select(Investor).where(Investor.name == "Карпенко"))).scalars().one()
    month = today().strftime("%Y-%m")
    t = await h.click(f"inv:{inv.id}:{month}")
    assert "Карпенко" in t and "управління" in t
    await h.click(f"pay_all:{inv.id}:{month}")
    async with Session() as s:
        inv = await s.get(Investor, inv.id)
        st = await statement(s, inv, month)
    assert st.paid == st.payable and st.remaining == 0


async def test_new_driver_and_insurance(h):
    from bot.db import Session
    from bot.models import Car
    async with Session() as s:
        car = (await s.execute(select(Car).where(Car.plate == "KA 2685 TC"))).scalars().one()
    await h.click(f"drvnew:{car.id}")
    await h.text("Петренко Іван")
    await h.text("0501234567")  # phone must NOT trigger quick payment
    await h.text("7000")
    await h.click("per:week")
    await h.click(f"ins:{car.id}")
    t = await h.text("01.12.2027")
    t = h.bot.session.texts()[-1]
    assert "Петренко Іван" in t and "7 000" in t and "01.12.2027" in t and "в оренді" in t


async def test_alert_digest_mentions_expired_insurance(h):
    from bot.alerts import build_digest
    from bot.models import Fleet
    from bot.db import Session
    async with Session() as s:
        fid = (await s.execute(select(Fleet.id))).scalar()
    d = await build_digest(fid, dt.date(2026, 12, 16))
    assert d and "KA 6200 TE" in d and "закінчилась" in d


async def _car(plate):
    from bot.db import Session
    from bot.models import Car
    from bot.services import get_car
    async with Session() as s:
        cid = (await s.execute(select(Car.id).where(Car.plate == plate))).scalar_one()
        return await get_car(s, cid)


async def test_rent_terms_fix_lexus_mazda_usd_tesla_weekly(h):
    from bot.services import current_rental
    for plate in ("KA 3830 EC", "KA 1421 MH"):
        r = current_rental(await _car(plate))
        assert (r.currency, r.period, r.rent_amount) == ("USD", "month", 500)
    r = current_rental(await _car("AA 4200 YD"))
    assert (r.currency, r.period, r.rent_amount) == ("UAH", "week", 4200)
    t = await h.text("3830")
    assert "$500/міс" in t


async def test_usd_payment_menu_and_quick(h):
    await h.text("💰 Оплата")
    await h.text("3830")
    assert "доларах" in h.bot.session.texts()[-1]
    await h.click("amt:500")
    await h.click("m:cash")
    t = await h.click("d:0")
    assert "$500" in t
    t = await h.text("1421 520$")
    assert "$520" in t
    t = await h.click("d:0")
    assert "$520" in t
    # paying a dollar car in hryvnias is also possible
    await h.text("💰 Оплата")
    await h.text("3830")
    await h.click("cur:UAH")
    await h.text("21000")
    await h.click("m:card")
    t = await h.click("d:0")
    assert "21 000 грн" in t


async def test_usd_in_investor_statement_and_payout(h):
    from bot.db import Session
    from bot.handlers.common import today
    from bot.models import Investor
    from bot.services import statement
    await h.text("3830 500$")
    await h.click("d:0")
    async with Session() as s:
        inv = (await s.execute(select(Investor).where(Investor.name == "Выговская"))).scalars().one()
        st = await statement(s, inv, today().strftime("%Y-%m"))
    assert st.payable_usd == 500
    month = today().strftime("%Y-%m")
    t = await h.click(f"inv:{inv.id}:{month}")
    assert "$500" in t and "грн" in t
    await h.click(f"pay_all:{inv.id}:{month}")
    async with Session() as s:
        st = await statement(s, inv, month)
    assert st.remaining == 0 and st.remaining_usd == 0 and st.paid_usd == 500
    t = await h.text("📊 Інвестори")
    assert "$500" in t
