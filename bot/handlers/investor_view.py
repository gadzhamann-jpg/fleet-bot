"""What an investor sees: only their own cars, read-only."""
import datetime as dt
from html import escape as e

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, KeyboardButton, Message, ReplyKeyboardMarkup
from sqlalchemy import select

from ..db import Session
from ..keyboards import ikb
from ..models import EXPENSE_CATEGORIES, Car, Expense, Investor, RentPeriod
from ..services import (
    car_lifetime, car_stats, current_rental, fee_for, get_car, investor_cars, investor_expenses,
    investor_payouts, last_payment_date, statement, usd_rate,
)
from ..texts import PERIOD, STATUS, fmt_date, statement_text
from ..util import money, money2, month_title, shift_month
from .common import today

router = Router(name="investor_view")

BTN_CARS = "🚗 Мої авто"
BTN_EXP = "🧾 Витрати"
BTN_MONTH = "📅 Звіт за місяць"
BTN_YEAR = "📆 За рік"
BTN_ROI = "🎯 Окупність"
BTN_PAYOUTS = "💸 Виплати"

INVESTOR_MENU = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text=BTN_CARS), KeyboardButton(text=BTN_EXP)],
              [KeyboardButton(text=BTN_MONTH), KeyboardButton(text=BTN_YEAR)],
              [KeyboardButton(text=BTN_ROI), KeyboardButton(text=BTN_PAYOUTS)]],
    resize_keyboard=True, is_persistent=True)


def welcome_text(name: str) -> str:
    return (f"Вітаю, {e(name)}! Тут видно лише ваші авто.\n\n"
            f"{BTN_CARS} — хто їздить, чи заплатив, дохід за місяць\n"
            f"{BTN_EXP} — ремонти й ТО з фото чеків\n"
            f"{BTN_MONTH} — скільки вам до виплати\n"
            f"{BTN_YEAR} — помісячно за рік\n"
            f"{BTN_ROI} — скільки авто вже повернули з ціни покупки\n"
            f"{BTN_PAYOUTS} — що вже виплачено\n\n"
            "Першого числа бот сам надішле звіт за минулий місяць.")


def _month() -> str:
    return today().strftime("%Y-%m")


async def _own_car(investor_id: int, car_id: int) -> Car | None:
    """Load a car only if it belongs to this investor."""
    async with Session() as s:
        car = await get_car(s, car_id)
    return car if car and car.investor_id == investor_id else None


@router.message(CommandStart())
@router.message(Command("help"))
async def start(m: Message, state: FSMContext, investor_id: int):
    await state.clear()
    async with Session() as s:
        inv = await s.get(Investor, investor_id)
    await m.answer(welcome_text(inv.name), reply_markup=INVESTOR_MENU)


@router.message(Command("myid"))
async def myid(m: Message):
    await m.answer(f"Ваш Telegram ID: <code>{m.from_user.id}</code>")


# ---- my cars ----

def _week_mark(r, last: dt.date | None) -> str:
    if not r:
        return "простій"
    days = (today() - last).days if last else 999
    limit = 31 if r.period == RentPeriod.MONTH else 7
    return "сплачено ✅" if days < limit else "ще не сплачено ⏳"


@router.message(F.text == BTN_CARS)
async def my_cars(m: Message, investor_id: int):
    month = _month()
    async with Session() as s:
        cars = await investor_cars(s, investor_id)
        lines = [f"🚗 <b>Ваші авто · {month_title(month)}</b>"]
        rows = []
        for car in cars:
            r = current_rental(car)
            last = await last_payment_date(s, car.id)
            st = await car_stats(s, car.id, month)
            period = "місяць" if r and r.period == RentPeriod.MONTH else "тиждень"
            lines.append(f"\n<b>{e(car.model)}</b> · {e(car.plate)}\n"
                         f"Водій: {e(r.driver.name.split()[0]) if r else '—'}\n"
                         f"Цей {period}: {_week_mark(r, last)}\n"
                         f"Дохід за місяць: {money2(st.income_month, st.usd_month)}")
            rows.append([(f"{car.model} · {car.plate}", f"icar:{car.id}")])
    if not cars:
        return await m.answer("За вами поки не записано жодного авто.")
    await m.answer("\n".join(lines), reply_markup=ikb(rows))


@router.callback_query(F.data.startswith("icar:"))
async def car_card(c: CallbackQuery, investor_id: int, fleet_id: int):
    await c.answer()
    car = await _own_car(investor_id, int(c.data.split(":")[1]))
    if not car:
        return
    month = _month()
    async with Session() as s:
        st = await car_stats(s, car.id, month)
        inv = await s.get(Investor, investor_id)
        lt = await car_lifetime(s, car, await fee_for(s, inv), await usd_rate(s, fleet_id), today())
    r = current_rental(car)
    lines = [f"🚗 <b>{e(car.model)}</b> · {e(car.plate)}{f' · {car.year}' if car.year else ''}",
             f"Статус: {STATUS.get(car.status, car.status)}"]
    if r:
        lines.append(f"Водій: {e(r.driver.name)}")
        lines.append(f"Оренда: {money(r.rent_amount, r.currency)}/{PERIOD.get(r.period, r.period)}")
    lines.append(f"Остання оплата: {fmt_date(st.last_paid)}")
    if car.insurance_until:
        lines.append(f"Страховка до: {fmt_date(car.insurance_until)}")
    lines.append(f"\n<b>{month_title(month)}</b>: дохід {money2(st.income_month, st.usd_month)}")
    lines.append(f"<b>За весь час</b>: дохід {money2(lt.income, lt.income_usd)}, "
                 f"ремонти/ТО {money(lt.expenses)}, управління {money(lt.fees)}")
    if lt.payback_pct is not None:
        lines.append(f"🎯 Окупність: <b>{lt.payback_pct}%</b> "
                     f"({money(lt.returned)} з {money(car.purchase_uah)})")
    await c.message.answer("\n".join(lines), reply_markup=ikb([[("📎 Чеки цього авто", f"irc:{car.id}")]]))


@router.callback_query(F.data.startswith("irc:"))
async def car_receipts(c: CallbackQuery, investor_id: int):
    await c.answer()
    car = await _own_car(investor_id, int(c.data.split(":")[1]))
    if not car:
        return
    async with Session() as s:
        xs = list((await s.execute(select(Expense).where(
            Expense.car_id == car.id, Expense.charge_to == "investor", Expense.photo_file_id.is_not(None))
            .order_by(Expense.date.desc()).limit(5))).scalars())
    if not xs:
        return await c.message.answer("Чеків по цьому авто ще немає.")
    for x in xs:
        await _send_receipt(c.message, x, car)


async def _send_receipt(msg: Message, x: Expense, car: Car):
    cap = (f"{car.model} · {car.plate}\n{fmt_date(x.date)} · {money(x.amount)} · "
           f"{EXPENSE_CATEGORIES.get(x.category, '')}{' · ' + x.description if x.description else ''}")
    try:
        await msg.answer_photo(x.photo_file_id, caption=cap)
    except Exception:
        await msg.answer_document(x.photo_file_id, caption=cap)


# ---- expenses ----

async def _expenses_view(investor_id: int, month: str):
    async with Session() as s:
        xs = await investor_expenses(s, investor_id, month)
    lines = [f"🧾 <b>Ремонти й ТО · {month_title(month)}</b>"]
    rows = []
    for x in xs:
        cat = EXPENSE_CATEGORIES.get(x.category, x.category)
        lines.append(f"\n{e(x.car.model)} · {e(cat)}{': ' + e(x.description) if x.description else ''}\n"
                     f"{money(x.amount)}, {fmt_date(x.date)}{' 📎' if x.photo_file_id else ''}")
        if x.photo_file_id:
            rows.append([(f"📷 Чек: {x.car.model} {money(x.amount)}", f"ix:{x.id}")])
    if xs:
        lines.append(f"\nРазом: <b>{money(sum(x.amount for x in xs))}</b>")
    else:
        lines.append("\nВитрат за цей місяць немає.")
    rows.append([("◀️", f"iexp:{shift_month(month, -1)}"), ("▶️", f"iexp:{shift_month(month, 1)}")])
    return "\n".join(lines), ikb(rows)


@router.message(F.text == BTN_EXP)
async def expenses(m: Message, investor_id: int):
    text, kb = await _expenses_view(investor_id, _month())
    await m.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("iexp:"))
async def expenses_month(c: CallbackQuery, investor_id: int):
    await c.answer()
    text, kb = await _expenses_view(investor_id, c.data.split(":")[1])
    await c.message.edit_text(text, reply_markup=kb)


@router.callback_query(F.data.startswith("ix:"))
async def one_receipt(c: CallbackQuery, investor_id: int):
    await c.answer()
    async with Session() as s:
        x = await s.get(Expense, int(c.data.split(":")[1]))
        car = await s.get(Car, x.car_id) if x else None
    if x and car and car.investor_id == investor_id and x.charge_to == "investor" and x.photo_file_id:
        await _send_receipt(c.message, x, car)


# ---- month report ----

async def month_report(investor_id: int, month: str) -> str:
    async with Session() as s:
        inv = await s.get(Investor, investor_id)
        st = await statement(s, inv, month)
    return statement_text(st)


def _month_kb(month: str):
    return ikb([[("◀️", f"imon:{shift_month(month, -1)}"), ("🧾 Витрати", f"iexp:{month}"),
                 ("▶️", f"imon:{shift_month(month, 1)}")]])


@router.message(F.text == BTN_MONTH)
async def month(m: Message, investor_id: int):
    mo = _month()
    await m.answer(await month_report(investor_id, mo), reply_markup=_month_kb(mo))


@router.callback_query(F.data.startswith("imon:"))
async def month_nav(c: CallbackQuery, investor_id: int):
    await c.answer()
    mo = c.data.split(":")[1]
    await c.message.edit_text(await month_report(investor_id, mo), reply_markup=_month_kb(mo))


# ---- year ----

async def year_view(investor_id: int, year: int):
    async with Session() as s:
        inv = await s.get(Investor, investor_id)
        months = [await statement(s, inv, f"{year}-{m:02d}") for m in range(1, 13)]
    lines = [f"📆 <b>{year} рік · {e(inv.name)}</b>\n"]
    tot = {"inc": 0, "usd": 0, "exp": 0, "fee": 0, "net": 0, "net_usd": 0, "paid": 0, "paid_usd": 0}
    for i, st in enumerate(months, 1):
        if not (st.income or st.income_usd or st.expenses):
            continue
        title = month_title(f"{year}-{i:02d}").split()[0]
        paid = " ✅" if (st.paid or st.paid_usd) and st.remaining <= 0 and st.remaining_usd <= 0 else ""
        lines.append(f"<b>{title}</b>: {money2(st.income, st.income_usd)}"
                     f"{f', ремонт −{money(st.expenses)}' if st.expenses else ''}"
                     f"{f', упр. −{money(st.fee)}' if st.fee else ''}"
                     f" → <b>{money2(st.payable, st.payable_usd)}</b>{paid}")
        tot["inc"] += st.income; tot["usd"] += st.income_usd; tot["exp"] += st.expenses
        tot["fee"] += st.fee; tot["net"] += st.payable; tot["net_usd"] += st.payable_usd
        tot["paid"] += st.paid; tot["paid_usd"] += st.paid_usd
    if len(lines) == 1:
        lines.append("За цей рік даних немає.")
    else:
        lines.append("\n━━━━━━━━━━")
        lines.append(f"Дохід: {money2(tot['inc'], tot['usd'])}")
        lines.append(f"Ремонти/ТО: −{money(tot['exp'])}")
        if tot["fee"]:
            lines.append(f"Управління: −{money(tot['fee'])}")
        lines.append(f"<b>Ваш дохід: {money2(tot['net'], tot['net_usd'])}</b>")
        lines.append(f"Виплачено: {money2(tot['paid'], tot['paid_usd'])}")
    kb = ikb([[(f"◀️ {year - 1}", f"iyear:{year - 1}"), (f"{year + 1} ▶️", f"iyear:{year + 1}")]])
    return "\n".join(lines), kb


@router.message(F.text == BTN_YEAR)
async def year(m: Message, investor_id: int):
    text, kb = await year_view(investor_id, today().year)
    await m.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("iyear:"))
async def year_nav(c: CallbackQuery, investor_id: int):
    await c.answer()
    text, kb = await year_view(investor_id, int(c.data.split(":")[1]))
    await c.message.edit_text(text, reply_markup=kb)


# ---- payback ----

@router.message(F.text == BTN_ROI)
async def roi(m: Message, investor_id: int, fleet_id: int):
    async with Session() as s:
        inv = await s.get(Investor, investor_id)
        fee = await fee_for(s, inv)
        rate = await usd_rate(s, fleet_id)
        lts = [await car_lifetime(s, car, fee, rate, today()) for car in await investor_cars(s, investor_id)]
    lines = ["🎯 <b>Скільки вже повернули авто</b>\n"]
    ret = price = avg = 0
    for lt in lts:
        if lt.payback_pct is None:
            lines.append(f"{e(lt.car.model)}: ціна покупки не вказана")
            continue
        lines.append(f"{e(lt.car.model)} · {e(lt.car.plate)}\n"
                     f"   {money(lt.returned)} з {money(lt.car.purchase_uah)} · <b>{lt.payback_pct}%</b>")
        ret += lt.returned; price += lt.car.purchase_uah; avg += max(lt.avg_month_net, 0)
    if price:
        lines.append(f"\nРазом: {money(ret)} з {money(price)} · <b>{round(ret / price * 100)}%</b>")
        if ret < price and avg > 0:
            lines.append(f"При доході як за останні 3 місяці повна окупність приблизно через "
                         f"<b>{-(-(price - ret) // avg)} міс.</b>")
    lines.append("\n<i>Повернуто = оренда − ремонти/ТО − управління. "
                 f"Долари пораховані за курсом {rate:g}.</i>")
    await m.answer("\n".join(lines))


# ---- payouts ----

@router.message(F.text == BTN_PAYOUTS)
async def payouts(m: Message, investor_id: int):
    async with Session() as s:
        ps = await investor_payouts(s, investor_id)
    if not ps:
        return await m.answer("💸 Виплат ще не записано.")
    lines = ["💸 <b>Ваші виплати</b>\n"]
    for p in ps:
        lines.append(f"{fmt_date(p.paid_at)} · <b>{money(p.amount, p.currency)}</b> за {month_title(p.month).lower()}")
    await m.answer("\n".join(lines))


@router.message()
async def fallback(m: Message):
    await m.answer("Оберіть розділ у меню нижче 👇", reply_markup=INVESTOR_MENU)


@router.callback_query()
async def fallback_cb(c: CallbackQuery):
    await c.answer("Ця дія недоступна", show_alert=False)
