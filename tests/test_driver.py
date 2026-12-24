"""Driver bot: invite, own car, payment claims, car problems, reminders."""
import datetime as dt
import re

import pytest
from aiogram.methods import SendDocument, SendMessage, SendPhoto
from aiogram.types import PhotoSize, Update
from sqlalchemy import func, select

from test_bot import _car, _invite, h  # noqa: F401  (h is a fixture)

MGR, DRV = 111, 700


async def _join(h, plate="KA 4600 TM", uid=DRV):
    """Manager invites the driver of a car; the driver opens the link. Returns the car."""
    from bot.services import current_rental
    car = await _car(plate)
    h.uid = MGR
    t = await h.click(f"dr_link:{current_rental(car).driver_id}")
    h.uid = uid
    await h.text("/start " + re.search(r"start=(drv_\S+)", t).group(1))
    return car


async def _set_last_payment(car, days_ago, **kw):
    """Leave exactly one payment for the car."""
    from bot.db import Session
    from bot.handlers.common import today
    from bot.models import Payment
    from sqlalchemy import delete
    async with Session() as s:
        await s.execute(delete(Payment).where(Payment.car_id == car.id))
        s.add(Payment(fleet_id=car.fleet_id, car_id=car.id, date=today() - dt.timedelta(days=days_ago),
                      amount=kw.get("amount", 6000)))
        await s.commit()


async def _count(model, *where):
    from bot.db import Session
    async with Session() as s:
        return (await s.execute(select(func.count(model.id)).where(*where))).scalar()


def _to(h, uid):
    return [m for m in h.bot.session.sent
            if isinstance(m, (SendMessage, SendPhoto, SendDocument)) and m.chat_id == uid]


def _body(m):
    return getattr(m, "text", None) or getattr(m, "caption", None) or ""


def _btn(m, contains):
    return next(b.callback_data for row in m.reply_markup.inline_keyboard for b in row if contains in b.text)


async def _album(h, group, caption=None, file_id="A1"):
    h.n += 1
    ph = [PhotoSize(file_id=file_id, file_unique_id="u", width=10, height=10)]
    await h.dp.feed_update(h.bot, Update(update_id=h.n, message=h._msg(
        photo=ph, caption=caption, media_group_id=group)))


async def test_invite_and_home(h):
    car = await _join(h)
    texts = "\n".join(_body(m) for m in _to(h, DRV))
    assert "Клименчук" in texts and "KA 4600 TM" in texts and "6 000 грн/тиж" in texts
    assert any("підключився" in _body(m) for m in _to(h, MGR))
    # nothing about the owner's money
    assert "Окупність" not in texts and car.investor.name not in texts
    # one-time, and managers do not burn it
    h.uid = MGR
    from bot.services import current_rental
    t = await h.click(f"dr_link:{current_rental(car).driver_id}")
    code = re.search(r"start=(drv_\S+)", t).group(1)
    assert "для водія" in await h.text(f"/start {code}")
    h.uid = 701
    await h.text(f"/start {code}")
    h.uid = 702
    assert "недійсне" in await h.text(f"/start {code}")


async def test_driver_cannot_use_other_roles_buttons(h):
    from bot.models import Expense, Payment
    await _join(h)
    other = await _car("KA 1725 MC")
    before = await _count(Payment)
    for t in ("💰 Оплата", "1725 5500", "📊 Інвестори", "/import", "/adduser", "🔴 Боржники"):
        assert "Оберіть дію" in await h.text(t)
    n = len(_to(h, DRV))
    for d in (f"car:{other.id}", f"cpay:{other.id}", "dr_home", "dr_debt", "cl_ok:1", f"setst:{other.id}:sold"):
        await h.click(d)
    assert len(_to(h, DRV)) == n
    assert await _count(Payment) == before and await _count(Expense) == 0


@pytest.mark.parametrize("days,expect,owed", [
    (3, "Наступна оплата", None), (7, "Сьогодні день оплати", None),
    (9, "прострочено", "6 000 грн"), (15, "прострочено", "12 000 грн")])
async def test_debt_states(h, days, expect, owed):
    car = await _join(h)
    await _set_last_payment(car, days, amount=100)
    t = await h.text("🚗 Моє авто")
    assert expect in t
    assert (f"До сплати: <b>{owed}</b>" in t) if owed else ("До сплати" not in t)


async def test_hide_debt(h):
    car = await _join(h)
    await _set_last_payment(car, 15)
    h.uid = MGR
    assert "борг: ні" in await h.click("dr_debt")
    h.uid = DRV
    t = await h.text("🚗 Моє авто")
    assert "прострочено" not in t and "До сплати" not in t


async def test_monthly_due_date():
    from bot.util import add_month
    assert add_month(dt.date(2026, 12, 31), 2) == dt.date(2027, 2, 28)
    assert add_month(dt.date(2026, 11, 30), 1) == dt.date(2026, 12, 30)


async def test_claim_confirmed_once(h):
    from bot.models import Payment
    car = await _join(h)
    await _set_last_payment(car, 7)
    await h.text("✅ Я оплатив")
    await h.click("amt:6000")
    await h.click("m:card")
    await h.photo()
    assert "Повідомлю" in _body(_to(h, DRV)[-1])
    assert await _count(Payment, Payment.car_id == car.id) == 1  # not counted yet
    req = _to(h, MGR)[-1]
    assert isinstance(req, SendPhoto) and "6 000 грн" in req.caption and "KA 4600 TM" in req.caption
    # a second claim is not possible while the first one waits
    assert "ще чекає" in await h.text("✅ Я оплатив")
    h.uid = MGR
    await h.click(_btn(req, "Підтвердити"))
    assert "зараховано" in _body(_to(h, DRV)[-1])
    await h.click(_btn(req, "Підтвердити"))
    await h.click(_btn(req, "Не отримав"))
    assert await _count(Payment, Payment.car_id == car.id) == 2
    # undo tells the driver
    undo = next(m for m in reversed(_to(h, MGR)) if "Оплату записано" in _body(m))
    await h.click(_btn(undo, "Скасувати"))
    assert "скасував" in _body(_to(h, DRV)[-1])
    assert await _count(Payment, Payment.car_id == car.id) == 1


async def test_claim_cash_other_amount_and_reject(h):
    from bot.db import Session
    from bot.models import Payment
    car = await _join(h)
    await _set_last_payment(car, 7)
    await h.text("✅ Я оплатив")
    await h.click("amt_other")
    await h.text("5000")
    await h.click("m:cash")
    req = _to(h, MGR)[-1]
    h.uid = MGR
    await h.click(_btn(req, "Інша сума"))
    await h.text("4500")
    async with Session() as s:
        p = (await s.execute(select(Payment).order_by(Payment.id.desc()))).scalars().first()
    assert (p.amount, p.method, p.car_id) == (4500, "cash", car.id) and p.driver_id
    assert "4 500" in _body(_to(h, DRV)[-1])
    h.uid = DRV
    assert "4 500" in await h.text("🧾 Мої оплати")
    await h.text("✅ Я оплатив")
    await h.click("amt:6000")
    await h.click("m:cash")
    h.uid = MGR
    await h.click(_btn(_to(h, MGR)[-1], "Не отримав"))
    assert "не підтвердив" in _body(_to(h, DRV)[-1])
    assert await _count(Payment, Payment.car_id == car.id) == 2


@pytest.mark.parametrize("manual_first", [True, False])
async def test_no_double_payment(h, manual_first):
    """The manager writes the money down by hand and the driver also reports it."""
    from bot.models import Payment
    car = await _join(h)
    await _set_last_payment(car, 7)

    async def manual():
        h.uid = MGR
        await h.text("4600 6000")
        await h.click("d:0")

    async def claim():
        h.uid = DRV
        await h.text("✅ Я оплатив")
        await h.click("amt:6000")
        await h.click("m:cash")

    if manual_first:
        await manual()
        await claim()
        data = _btn(_to(h, MGR)[-1], "Вже записано")
    else:
        await claim()
        await manual()
        data = h.button("та сама оплата")
    h.uid = MGR
    await h.click(data)
    assert await _count(Payment, Payment.car_id == car.id) == 2
    assert "зараховано" in _body(_to(h, DRV)[-1])


async def test_withdraw_claim(h):
    from bot.models import Payment
    car = await _join(h)
    before = await _count(Payment, Payment.car_id == car.id)
    await h.text("✅ Я оплатив")
    await h.click("amt:6000")
    await h.click("m:cash")
    req = _to(h, MGR)[-1]
    await h.text("✅ Я оплатив")
    assert "Відкликано" in await h.click(h.button("Відкликати"))
    h.uid = MGR
    await h.click(_btn(req, "Підтвердити"))
    assert await _count(Payment, Payment.car_id == car.id) == before


async def test_issue_text_photo_and_answers(h):
    await _join(h)
    await h.text("🛠 Проблема з авто")
    await h.text("Стукає підвіска <спереду>")
    await h.photo()
    req = _to(h, MGR)[-1]
    assert isinstance(req, SendPhoto) and "&lt;спереду&gt;" in req.caption
    h.uid = MGR
    await h.click(_btn(req, "Прийняв"))
    assert "прийняв" in _body(_to(h, DRV)[-1])
    h.uid = DRV
    assert "Стукає" in await h.text("🚗 Моє авто")
    h.uid = MGR
    await h.click(_btn(req, "Вирішено"))
    assert "вирішено" in _body(_to(h, DRV)[-1])
    h.uid = DRV
    assert "Стукає" not in await h.text("🚗 Моє авто")


async def test_issue_album_and_no_photo(h):
    await _join(h)
    await h.text("🛠 Проблема з авто")
    await _album(h, "g1", "Розбите дзеркало", "A1")
    await _album(h, "g1", None, "A2")
    assert [m.photo for m in _to(h, MGR)[-2:]] == ["A1", "A2"]
    await h.text("🛠 Проблема з авто")
    await h.text("Горить чек")
    await h.click("d_nophoto")
    assert "Горить чек" in _body(_to(h, MGR)[-1])


async def test_loose_receipt_photo(h):
    await _join(h)
    assert "Що на фото" in await h.photo()
    await h.click("d_loose:pay")
    await h.click("amt:6000")
    req = _to(h, MGR)[-1]
    assert isinstance(req, SendPhoto) and "картка" in req.caption


async def test_menu_button_inside_dialog(h):
    from bot.db import Session
    from bot.models import Fleet
    await _join(h)
    await h.text("✅ Я оплатив")
    assert "Опишіть" in await h.text("🛠 Проблема з авто")
    h.uid = MGR
    await h.click("dr_card")
    await h.text("🚗 Авто")
    async with Session() as s:
        assert (await s.execute(select(Fleet))).scalars().first().driver_card is None
    await h.click("dr_card")
    await h.text("4444 5555 6666 7777 Андрій")
    h.uid = DRV
    assert "4444 5555" in await h.text("🚗 Моє авто")


async def test_reminders(h):
    from bot.alerts import send_driver_reminders
    from bot.handlers.common import today
    car = await _join(h)
    await _set_last_payment(car, 0)

    async def after(days):
        return await send_driver_reminders(h.bot, car.fleet_id, today() + dt.timedelta(days=days))

    assert [d for d in range(0, 25) if await after(d)] == [7, 9, 12, 15, 18, 21]
    h.uid = MGR
    await h.click("dr_setrem:eve")
    assert [d for d in range(0, 9) if await after(d)] == [6]
    assert "Завтра" in _body(_to(h, DRV)[-1])
    await h.click("dr_setrem:off")
    assert not await after(7)
    await h.click("dr_setrem:day")
    # silent while a claim waits, and while the car is in repair
    h.uid = DRV
    await h.text("✅ Я оплатив")
    await h.click("amt:6000")
    await h.click("m:cash")
    assert not await after(7)
    h.uid = MGR
    await h.click(_btn(_to(h, MGR)[-1], "Не отримав"))
    assert await after(7)
    await h.click(f"setst:{car.id}:repair")
    assert not await after(7)


async def test_new_driver_does_not_inherit_payments(h):
    """Same car, new driver: the previous driver's payments are not shown or counted."""
    car = await _join(h)
    h.uid = MGR
    await h.click(f"drvnew:{car.id}")
    for t in ("Новий Водій", "0501112233", "7000"):
        await h.text(t)
    await h.click("per:week")
    h.uid = DRV
    assert "не записано авто" in await h.text("🚗 Моє авто")
    await _join(h, uid=703)
    t = await h.text("🚗 Моє авто")
    assert "Сьогодні день оплати" in t and "Остання оплата" not in t
    assert "Поки немає" in await h.text("🧾 Мої оплати")


async def test_revoke(h):
    from bot.db import Session
    from bot.models import User
    await _join(h)
    async with Session() as s:
        uid = (await s.execute(select(User.id).where(User.tg_id == DRV))).scalar_one()
    h.uid = MGR
    await h.click(f"dr_off:{uid}")
    h.uid = DRV
    assert "Немає доступу" in await h.text("🚗 Моє авто")


async def test_reimport_keeps_access(h):
    from bot.db import Session
    from bot.importer import import_sheet, read_rows
    from bot.main import SEED
    car = await _join(h)
    await h.text("✅ Я оплатив")
    await h.click("amt:6000")
    await h.click("m:cash")
    h.uid = MGR
    _, code = await _invite(h, "Карпенко")
    h.uid = 555
    await h.text(f"/start inv_{code}")
    async with Session() as s:
        await import_sheet(s, car.fleet_id, read_rows(SEED.read_bytes(), SEED.name), replace=True)
    h.uid = DRV
    assert "KA 4600 TM" in await h.text("🚗 Моє авто")
    h.uid = 555
    assert "KA 1725 MC" in await h.text("🚗 Мої авто")


async def test_manager_screens(h):
    car = await _join(h)
    h.uid = MGR
    assert "Підключено водіїв: 1 з" in await h.click("dr_home")
    await h.click("dr_list")
    assert "Підключено" in await h.click(h.button("✅ Клименчук"))
    assert "Так це бачить водій" in await h.click(h.button("Що бачить водій"))
    await h.click(f"drv:{car.id}")
    assert h.button("Доступ водія")
