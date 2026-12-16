import re
from html import escape as e

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from ..db import Session
from ..keyboards import BTN_EXP, CATEGORY_KB, CHARGE_KB, SKIP_KB, amount_kb, car_picker, ikb
from ..models import EXPENSE_CATEGORIES, Expense
from ..services import find_cars, get_car, list_cars
from ..texts import CHARGE, fmt_date
from ..util import money, parse_amount
from .common import today

router = Router(name="expenses")


class ExpFlow(StatesGroup):
    car = State()
    category = State()
    amount = State()
    description = State()
    photo = State()
    charge = State()


GUESS = {"масл": "to", "то ": "to", "фільтр": "to", "шин": "tires", "резин": "tires",
         "страх": "insurance", "штраф": "fine", "мий": "wash", "ремонт": "repair"}


async def _next(msg: Message, state: FSMContext, fleet_id: int, edit=False):
    """Ask for the first missing piece of the expense, or save it."""
    d = await state.get_data()

    async def say(text, kb=None):
        if edit:
            await msg.edit_text(text, reply_markup=kb)
        else:
            await msg.answer(text, reply_markup=kb)

    if "car_id" not in d:
        async with Session() as s:
            cars = await list_cars(s, fleet_id)
        await state.set_state(ExpFlow.car)
        return await say("🔧 Для якого авто витрата? Оберіть або напишіть цифри номера.",
                         car_picker(cars, "ecar"))
    if "category" not in d:
        await state.set_state(ExpFlow.category)
        return await say("Що за витрата?", CATEGORY_KB)
    if "amount" not in d:
        await state.set_state(ExpFlow.amount)
        return await say("Скільки коштувало? Напишіть суму.", amount_kb([]))
    if "description" not in d:
        await state.set_state(ExpFlow.description)
        return await say("Короткий опис (напр. «заміна колодок») або пропустіть.", SKIP_KB)
    if "photo" not in d:
        await state.set_state(ExpFlow.photo)
        return await say("📎 Надішліть фото чека або пропустіть.", SKIP_KB)
    if "charge_to" not in d:
        await state.set_state(ExpFlow.charge)
        return await say("Хто платить за це?", CHARGE_KB)

    await state.clear()
    async with Session() as s:
        x = Expense(fleet_id=fleet_id, car_id=d["car_id"], date=today(), amount=d["amount"],
                    category=d["category"], description=d["description"] or None,
                    photo_file_id=d["photo"] or None, charge_to=d["charge_to"],
                    created_by=d.get("uid"))
        s.add(x)
        await s.commit()
        car = await get_car(s, d["car_id"])
    text = (f"✅ Витрату записано\n🚗 <b>{e(car.plate)}</b> {e(car.model)}\n"
            f"{money(x.amount)} · {EXPENSE_CATEGORIES[x.category]}"
            f"{' · ' + e(x.description) if x.description else ''}\n"
            f"Платить: {CHARGE[x.charge_to]} · {fmt_date(x.date)}{' · 📎 чек' if x.photo_file_id else ''}")
    await say(text, ikb([[("↩️ Скасувати запис", f"undo:exp:{x.id}"), ("🚗 Картка авто", f"car:{car.id}")]]))


@router.message(F.text == BTN_EXP)
async def exp_start(m: Message, state: FSMContext, fleet_id: int):
    await state.clear()
    await state.update_data(uid=m.from_user.id)
    await _next(m, state, fleet_id)


@router.callback_query(F.data.startswith("cexp:"))
async def exp_from_card(c: CallbackQuery, state: FSMContext, fleet_id: int):
    await c.answer()
    await state.clear()
    await state.update_data(uid=c.from_user.id, car_id=int(c.data.split(":")[1]))
    await _next(c.message, state, fleet_id)


@router.message(ExpFlow.car, F.text)
async def exp_car_text(m: Message, state: FSMContext, fleet_id: int):
    async with Session() as s:
        found = await find_cars(s, fleet_id, m.text)
    if not found:
        return await m.answer("Не знайшов такого авто. Спробуйте ще раз (напр. 4600).")
    if len(found) > 1:
        return await m.answer("Знайшов кілька, оберіть:", reply_markup=car_picker(found, "ecar"))
    await state.update_data(car_id=found[0].id)
    await _next(m, state, fleet_id)


@router.callback_query(ExpFlow.car, F.data.startswith("ecar:"))
async def exp_car_cb(c: CallbackQuery, state: FSMContext, fleet_id: int):
    await c.answer()
    await state.update_data(car_id=int(c.data.split(":")[1]))
    await _next(c.message, state, fleet_id, edit=True)


@router.callback_query(ExpFlow.category, F.data.startswith("cat:"))
async def exp_cat(c: CallbackQuery, state: FSMContext, fleet_id: int):
    await c.answer()
    await state.update_data(category=c.data.split(":")[1])
    await _next(c.message, state, fleet_id, edit=True)


@router.message(ExpFlow.amount, F.text)
async def exp_amount(m: Message, state: FSMContext, fleet_id: int):
    amt = parse_amount(m.text)
    if not amt or amt <= 0 or amt > 5_000_000:
        return await m.answer("Напишіть суму числом, напр. 2500")
    await state.update_data(amount=amt)
    await _next(m, state, fleet_id)


@router.message(ExpFlow.description, F.text)
async def exp_desc(m: Message, state: FSMContext, fleet_id: int):
    await state.update_data(description=m.text.strip()[:500])
    await _next(m, state, fleet_id)


@router.message(ExpFlow.photo, F.photo)
async def exp_photo(m: Message, state: FSMContext, fleet_id: int):
    await state.update_data(photo=m.photo[-1].file_id)
    await _next(m, state, fleet_id)


@router.message(ExpFlow.photo, F.document)
async def exp_photo_doc(m: Message, state: FSMContext, fleet_id: int):
    await state.update_data(photo=m.document.file_id)
    await _next(m, state, fleet_id)


@router.callback_query(F.data == "skip", ExpFlow.description)
async def skip_desc(c: CallbackQuery, state: FSMContext, fleet_id: int):
    await c.answer()
    await state.update_data(description="")
    await _next(c.message, state, fleet_id, edit=True)


@router.callback_query(F.data == "skip", ExpFlow.photo)
async def skip_photo(c: CallbackQuery, state: FSMContext, fleet_id: int):
    await c.answer()
    await state.update_data(photo="")
    await _next(c.message, state, fleet_id, edit=True)


@router.callback_query(ExpFlow.charge, F.data.startswith("ch:"))
async def exp_charge(c: CallbackQuery, state: FSMContext, fleet_id: int):
    await c.answer()
    await state.update_data(charge_to=c.data.split(":")[1])
    await _next(c.message, state, fleet_id, edit=True)


# Shortcut: send a receipt photo any time, optionally with caption "4600 2500 масло"
CAPTION_RE = re.compile(r"^\s*(\S*\d{4}\S*)\s+(\d[\d\s]*[кk]?)\b\s*(.*)$", re.S)


@router.message(StateFilter(None), F.photo)
async def photo_any(m: Message, state: FSMContext, fleet_id: int):
    await state.clear()
    data = {"uid": m.from_user.id, "photo": m.photo[-1].file_id}
    mt = CAPTION_RE.match(m.caption or "")
    if mt:
        async with Session() as s:
            found = await find_cars(s, fleet_id, mt.group(1))
        if len(found) == 1:
            data["car_id"] = found[0].id
        amt = parse_amount(mt.group(2))
        if amt:
            data["amount"] = amt
        desc = mt.group(3).strip()
        data["description"] = desc
        low = desc.lower() + " "
        for k, v in GUESS.items():
            if k in low:
                data["category"] = v
                break
    elif m.caption:
        data["description"] = m.caption.strip()
    await state.update_data(**data)
    await m.answer("📎 Чек отримав, записую як витрату.")
    await _next(m, state, fleet_id)


@router.callback_query(F.data.startswith("undo:exp:"))
async def undo_exp(c: CallbackQuery):
    xid = int(c.data.split(":")[2])
    async with Session() as s:
        x = await s.get(Expense, xid)
        if x:
            await s.delete(x)
            await s.commit()
    await c.message.edit_text("↩️ Запис витрати видалено.")
    await c.answer()


@router.callback_query(F.data.startswith("receipts:"))
async def show_receipts(c: CallbackQuery):
    """Send the last receipt photos of a car."""
    from sqlalchemy import select
    car_id = int(c.data.split(":")[1])
    async with Session() as s:
        xs = list((await s.execute(select(Expense).where(
            Expense.car_id == car_id, Expense.photo_file_id.is_not(None))
            .order_by(Expense.date.desc()).limit(5))).scalars())
    await c.answer()
    if not xs:
        return await c.message.answer("Чеків по цьому авто ще немає.")
    for x in xs:
        cap = f"{fmt_date(x.date)} · {money(x.amount)} · {EXPENSE_CATEGORIES.get(x.category, '')}"
        if x.description:
            cap += f" · {x.description}"
        try:
            await c.message.answer_photo(x.photo_file_id, caption=cap)
        except Exception:
            await c.message.answer_document(x.photo_file_id, caption=cap)
