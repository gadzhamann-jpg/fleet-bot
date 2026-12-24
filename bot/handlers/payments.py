import datetime as dt
import re
from html import escape as e

from aiogram import Bot, F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from ..db import Session
from ..keyboards import BTN_PAY, DATE_KB, METHOD_KB, amount_kb, car_picker, ikb
from ..models import Payment, PayMethod
from ..services import current_rental, find_cars, get_car, list_cars, pending_claims
from ..texts import fmt_date
from ..util import is_usd, money, parse_amount, parse_user_date
from .common import today
from .driver_requests import claim_payment_undone

router = Router(name="payments")


class PayFlow(StatesGroup):
    car = State()
    amount = State()
    method = State()
    date = State()


@router.message(F.text == BTN_PAY)
async def pay_start(m: Message, state: FSMContext, fleet_id: int):
    await state.clear()
    async with Session() as s:
        cars = await list_cars(s, fleet_id)
    await state.set_state(PayFlow.car)
    await m.answer("💰 За яке авто оплата? Оберіть або напишіть цифри номера.",
                   reply_markup=car_picker(cars, "pcar"))


@router.message(PayFlow.car, F.text)
async def pay_car_text(m: Message, state: FSMContext, fleet_id: int):
    async with Session() as s:
        found = await find_cars(s, fleet_id, m.text)
    if not found:
        return await m.answer("Не знайшов такого авто. Спробуйте ще раз (напр. 4600).")
    if len(found) > 1:
        return await m.answer("Знайшов кілька, оберіть:", reply_markup=car_picker(found, "pcar"))
    await _ask_amount(m, state, found[0].id)


@router.callback_query(PayFlow.car, F.data.startswith("pcar:"))
async def pay_car_cb(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await _ask_amount(c.message, state, int(c.data.split(":")[1]), edit=True)


@router.callback_query(F.data.startswith("cpay:"))
async def pay_from_card(c: CallbackQuery, state: FSMContext):
    """'Оплата' button on a car card."""
    await c.answer()
    await state.clear()
    await _ask_amount(c.message, state, int(c.data.split(":")[1]))


async def _ask_amount(msg: Message, state: FSMContext, car_id: int, edit=False):
    async with Session() as s:
        car = await get_car(s, car_id)
    r = current_rental(car)
    cur = r.currency if r else "UAH"
    await state.update_data(car_id=car_id, driver_id=r.driver_id if r else None, currency=cur)
    await state.set_state(PayFlow.amount)
    text, kb = _amount_prompt(car, r, cur)
    if edit:
        await msg.edit_text(text, reply_markup=kb)
    else:
        await msg.answer(text, reply_markup=kb)


def _amount_prompt(car, r, cur: str):
    who = f"\nВодій: {e(r.driver.name)}" if r else ""
    same = r and r.rent_amount and r.currency == cur
    suggest = [r.rent_amount, r.rent_amount * 2] if same else []
    cur_name = "доларах ($)" if cur == "USD" else "гривнях"
    text = (f"🚗 <b>{e(car.plate)}</b> {e(car.model)}{who}\n\n"
            f"Скільки отримали в <b>{cur_name}</b>? Оберіть суму або натисніть «✍️ Інша сума».")
    other = ("💱 Отримав у гривнях", "cur:UAH") if cur == "USD" else ("💱 Отримав у доларах", "cur:USD")
    return text, amount_kb(suggest, cur, extra=other)


@router.callback_query(PayFlow.amount, F.data.startswith("cur:"))
async def pay_currency(c: CallbackQuery, state: FSMContext):
    await c.answer()
    cur = c.data.split(":")[1]
    await state.update_data(currency=cur)
    d = await state.get_data()
    async with Session() as s:
        car = await get_car(s, d["car_id"])
    text, kb = _amount_prompt(car, current_rental(car), cur)
    await c.message.edit_text(text, reply_markup=kb)


@router.callback_query(PayFlow.amount, F.data == "amt_other")
async def pay_amount_other(c: CallbackQuery, state: FSMContext):
    await c.answer()
    cur = (await state.get_data()).get("currency", "UAH")
    example = "480$" if cur == "USD" else "4250"
    await c.message.edit_text(f"✍️ Напишіть суму, яку фактично отримали, наприклад <code>{example}</code>",
                              reply_markup=ikb([[("✖️ Скасувати", "cancel")]]))


@router.callback_query(PayFlow.amount, F.data.startswith("amt:"))
async def pay_amount_cb(c: CallbackQuery, state: FSMContext):
    await c.answer()
    amt = int(c.data.split(":")[1])
    await state.update_data(amount=amt)
    await state.set_state(PayFlow.method)
    cur = (await state.get_data()).get("currency", "UAH")
    await c.message.edit_text(f"Сума: <b>{money(amt, cur)}</b>\nЯк заплатив?", reply_markup=METHOD_KB)


@router.message(PayFlow.amount, F.text)
async def pay_amount_text(m: Message, state: FSMContext):
    amt = parse_amount(m.text)
    if not amt or amt <= 0 or amt > 1_000_000:
        return await m.answer("Напишіть суму числом, напр. 6000 (або 500$ для доларів)")
    if is_usd(m.text):
        await state.update_data(currency="USD")
    await state.update_data(amount=amt)
    await state.set_state(PayFlow.method)
    cur = (await state.get_data()).get("currency", "UAH")
    await m.answer(f"Сума: <b>{money(amt, cur)}</b>\nЯк заплатив?", reply_markup=METHOD_KB)


@router.callback_query(PayFlow.method, F.data.startswith("m:"))
async def pay_method(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.update_data(method=c.data.split(":")[1])
    await state.set_state(PayFlow.date)
    await c.message.edit_text("Коли отримали? Оберіть або напишіть дату (напр. 15.12).",
                              reply_markup=DATE_KB)


@router.callback_query(PayFlow.date, F.data.startswith("d:"))
async def pay_date_cb(c: CallbackQuery, state: FSMContext, fleet_id: int):
    await c.answer()
    d = today() - dt.timedelta(days=int(c.data.split(":")[1]))
    await _save(c.message, state, fleet_id, d, c.from_user.id, edit=True)


@router.message(PayFlow.date, F.text)
async def pay_date_text(m: Message, state: FSMContext, fleet_id: int):
    d = parse_user_date(m.text, today())
    if not d:
        return await m.answer("Не зрозумів дату. Напишіть як 15.12 або 15.12.2026")
    await _save(m, state, fleet_id, d, m.from_user.id)


async def _save(msg: Message, state: FSMContext, fleet_id: int, d: dt.date, uid: int, edit=False):
    data = await state.get_data()
    await state.clear()
    async with Session() as s:
        p = Payment(fleet_id=fleet_id, car_id=data["car_id"], driver_id=data.get("driver_id"),
                    date=d, amount=data["amount"], currency=data.get("currency", "UAH"),
                    method=data.get("method", PayMethod.CASH),
                    created_by=uid)
        s.add(p)
        await s.commit()
        car = await get_car(s, data["car_id"])
        claim = next((x for x in await pending_claims(s, fleet_id) if x.car_id == car.id), None)
    text = (f"✅ Оплату записано\n🚗 <b>{e(car.plate)}</b> {e(car.model)}\n"
            f"{money(p.amount, p.currency)} · {'💳 картка' if p.method == 'card' else '💵 готівка'} · {fmt_date(d)}")
    rows = [[("↩️ Скасувати запис", f"undo:pay:{p.id}"), ("🚗 Картка авто", f"car:{car.id}")]]
    r = current_rental(car)
    if r and r.currency == p.currency and 0 < p.amount < r.rent_amount:
        text += (f"\n\nЦе менше за оренду ({money(r.rent_amount, r.currency)}). "
                 "Якщо водій здає авто, натисніть «🚪 Водій здав авто», "
                 "тоді бот не рахуватиме по ньому борг і не нагадуватиме.")
        rows.append([("🚪 Водій здав авто", f"drvend:{car.id}")])
    if claim:
        text += (f"\n\n⚠️ Водій повідомляв про оплату {money(claim.amount, claim.currency)} від {fmt_date(claim.date)}. "
                 "Якщо це вона, натисніть кнопку, щоб не записати двічі.")
        rows.append([("☑️ Так, це та сама оплата", f"cl_dup:{claim.id}:{p.id}")])
    kb = ikb(rows)
    if edit:
        await msg.edit_text(text, reply_markup=kb)
    else:
        await msg.answer(text, reply_markup=kb)


# Quick entry: "4600 6000" or "4600 6000 картка"
QUICK_RE = re.compile(r"^\s*([A-Za-zА-Яа-яІіЇїЄє]{0,2}\s?\d{4}\s?[A-Za-zА-Яа-яІіЇїЄє]{0,2})\s+(\$?\s?\d[\d\s]*[кk]?\s?(?:\$|дол\w*|usd)?)\s*(карт\w*|кеш|готів\w*|нал\w*)?\s*$", re.I)


@router.message(StateFilter(None), F.text.regexp(QUICK_RE))
async def quick_pay(m: Message, state: FSMContext, fleet_id: int):
    mt = QUICK_RE.match(m.text)
    async with Session() as s:
        found = await find_cars(s, fleet_id, mt.group(1))
    amt = parse_amount(mt.group(2))
    if len(found) != 1 or not amt:
        return await m.answer("Не знайшов авто за цим номером. Натисніть 💰 Оплата.")
    car = found[0]
    r = current_rental(car)
    method = "card" if (mt.group(3) or "").lower().startswith("карт") else "cash"
    cur = "USD" if is_usd(mt.group(2)) else "UAH"
    await state.clear()
    await state.update_data(car_id=car.id, driver_id=r.driver_id if r else None, amount=amt,
                            method=method, currency=cur)
    await state.set_state(PayFlow.date)
    who = f" · {e(r.driver.name)}" if r else ""
    await m.answer(f"💰 <b>{e(car.plate)}</b> {e(car.model)}{who}\n"
                   f"{money(amt, cur)} · {'💳 картка' if method == 'card' else '💵 готівка'}\n\nКоли отримали?",
                   reply_markup=DATE_KB)


@router.callback_query(F.data.startswith("undo:pay:"))
async def undo_pay(c: CallbackQuery, bot: Bot):
    pid = int(c.data.split(":")[2])
    async with Session() as s:
        p = await s.get(Payment, pid)
        if p:
            await s.delete(p)
            await s.commit()
    await c.message.edit_text("↩️ Запис оплати видалено.")
    await c.answer()
    await claim_payment_undone(bot, pid)
