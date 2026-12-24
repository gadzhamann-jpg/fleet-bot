import datetime as dt
from html import escape as e

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy import func, select

from ..db import Session
from ..keyboards import BTN_CARS, CANCEL_ROW, SKIP_KB, car_picker, ikb
from ..models import Car, CarStatus, Driver, Fleet, Investor, Rental, RentPeriod
from ..services import car_stats, current_rental, find_cars, get_car, list_cars
from ..texts import STATUS, car_card, fmt_date
from ..util import is_usd, money, normalize_plate, parse_amount, parse_user_date
from .common import today

router = Router(name="cars")


def card_kb(car: Car):
    return ikb([
        [("💰 Оплата", f"cpay:{car.id}"), ("🔧 Витрата", f"cexp:{car.id}")],
        [("👤 Водій / оренда", f"drv:{car.id}"), ("🛡 Страховка", f"ins:{car.id}")],
        [("🔁 Статус", f"st:{car.id}"), ("📎 Чеки", f"receipts:{car.id}")],
    ])


async def send_card(msg: Message, car_id: int, edit=False):
    async with Session() as s:
        car = await get_car(s, car_id)
        month = today().strftime("%Y-%m")
        st = await car_stats(s, car_id, month)
        fleet = await s.get(Fleet, car.fleet_id)
    text = car_card(car, st, month, today(), fleet.usd_rate if fleet else 45.0)
    if edit:
        await msg.edit_text(text, reply_markup=card_kb(car))
    else:
        await msg.answer(text, reply_markup=card_kb(car))


@router.message(F.text == BTN_CARS)
async def cars_list(m: Message, state: FSMContext, fleet_id: int):
    await state.clear()
    async with Session() as s:
        cars = await list_cars(s, fleet_id)
    counts = {}
    for c in cars:
        counts[c.status] = counts.get(c.status, 0) + 1
    summary = " · ".join(f"{STATUS[k]}: {v}" for k, v in counts.items())
    rows = [[(f"{STATUS[c.status].split()[0]} {c.plate} {c.model}", f"car:{c.id}")] for c in cars]
    await m.answer(f"🚗 <b>Авто: {len(cars)}</b>\n{summary}\n\nОберіть авто або напишіть номер:",
                   reply_markup=ikb(rows))


@router.callback_query(F.data.startswith("car:"))
async def car_cb(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.clear()
    await send_card(c.message, int(c.data.split(":")[1]))


# ---- status ----

@router.callback_query(F.data.startswith("st:"))
async def status_ask(c: CallbackQuery):
    await c.answer()
    cid = c.data.split(":")[1]
    await c.message.answer("Новий статус авто:", reply_markup=ikb(
        [[(v, f"setst:{cid}:{k}")] for k, v in STATUS.items()] + [CANCEL_ROW]))


@router.callback_query(F.data.startswith("setst:"))
async def status_set(c: CallbackQuery):
    _, cid, st = c.data.split(":")
    async with Session() as s:
        car = await get_car(s, int(cid))
        car.status = st
        if st in (CarStatus.IDLE, CarStatus.SOLD):
            r = current_rental(car)
            if r:
                r.end_date = today()
        await s.commit()
    await c.answer("Збережено")
    await send_card(c.message, int(cid), edit=True)


# ---- insurance ----

class InsFlow(StatesGroup):
    date = State()


@router.callback_query(F.data.startswith("ins:"))
async def ins_ask(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.set_state(InsFlow.date)
    await state.update_data(car_id=int(c.data.split(":")[1]))
    await c.message.answer("🛡 До якої дати нова страховка? Напишіть, напр. 14.12.2027",
                           reply_markup=ikb([CANCEL_ROW]))


@router.message(InsFlow.date, F.text)
async def ins_set(m: Message, state: FSMContext):
    d = parse_user_date(m.text, today())
    if not d:
        return await m.answer("Не зрозумів дату. Приклад: 14.12.2027")
    data = await state.get_data()
    await state.clear()
    async with Session() as s:
        car = await s.get(Car, data["car_id"])
        car.insurance_until = d
        await s.commit()
    await m.answer(f"✅ Страховка до {fmt_date(d)}")
    await send_card(m, data["car_id"])


# ---- driver / rental ----

class DrvFlow(StatesGroup):
    name = State()
    phone = State()
    rent = State()
    period = State()


@router.callback_query(F.data.startswith("drv:"))
async def drv_menu(c: CallbackQuery, state: FSMContext):
    await c.answer()
    cid = int(c.data.split(":")[1])
    async with Session() as s:
        car = await get_car(s, cid)
    r = current_rental(car)
    rows = [[("👤 Новий водій", f"drvnew:{cid}")]]
    if r:
        rows.append([("🤖 Доступ водія до бота", f"dr_acc:{r.driver_id}")])
        rows.append([("💵 Змінити суму оренди", f"drvrent:{cid}")])
        rows.append([("🚪 Водій здав авто", f"drvend:{cid}")])
    rows.append(CANCEL_ROW)
    cur = f"Зараз: {e(r.driver.name)}, {money(r.rent_amount, r.currency)}" if r else "Зараз водія немає."
    await c.message.answer(f"🚗 <b>{e(car.plate)}</b>\n{cur}", reply_markup=ikb(rows))


@router.callback_query(F.data.startswith("drvend:"))
async def drv_end(c: CallbackQuery):
    cid = int(c.data.split(":")[1])
    async with Session() as s:
        car = await get_car(s, cid)
        r = current_rental(car)
        if r:
            r.end_date = today()
        car.status = CarStatus.IDLE
        await s.commit()
    await c.answer("Готово")
    await c.message.edit_text("✅ Оренду завершено, авто у простої.")


@router.callback_query(F.data.startswith("drvnew:"))
async def drv_new(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.clear()
    await state.update_data(car_id=int(c.data.split(":")[1]))
    await state.set_state(DrvFlow.name)
    await c.message.edit_text("Прізвище та ім'я нового водія:", reply_markup=ikb([CANCEL_ROW]))


@router.callback_query(F.data.startswith("drvrent:"))
async def drv_rent_only(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.clear()
    await state.update_data(car_id=int(c.data.split(":")[1]), rent_only=True)
    await state.set_state(DrvFlow.rent)
    await c.message.edit_text("Нова сума оренди: напр. <code>6000</code> (грн) або <code>500$</code> (долари):",
                              reply_markup=ikb([CANCEL_ROW]))


@router.message(DrvFlow.name, F.text)
async def drv_name(m: Message, state: FSMContext):
    await state.update_data(name=m.text.strip()[:120])
    await state.set_state(DrvFlow.phone)
    await m.answer("Телефон водія (або пропустіть):", reply_markup=SKIP_KB)


async def _ask_rent(msg: Message, state: FSMContext):
    await state.set_state(DrvFlow.rent)
    await msg.answer("Сума оренди: напр. <code>6000</code> (грн) або <code>500$</code> (долари):",
                     reply_markup=ikb([CANCEL_ROW]))


@router.message(DrvFlow.phone, F.text)
async def drv_phone(m: Message, state: FSMContext):
    await state.update_data(phone=m.text.strip()[:32])
    await _ask_rent(m, state)


@router.callback_query(DrvFlow.phone, F.data == "skip")
async def drv_phone_skip(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.update_data(phone=None)
    await _ask_rent(c.message, state)


@router.message(DrvFlow.rent, F.text)
async def drv_rent(m: Message, state: FSMContext):
    amt = parse_amount(m.text)
    if not amt:
        return await m.answer("Напишіть суму числом, напр. 6000")
    await state.update_data(rent=amt, currency="USD" if is_usd(m.text) else "UAH")
    await state.set_state(DrvFlow.period)
    await m.answer("Як платить?", reply_markup=ikb(
        [[("Щотижня", "per:week"), ("Щомісяця", "per:month")], CANCEL_ROW]))


@router.callback_query(DrvFlow.period, F.data.startswith("per:"))
async def drv_period(c: CallbackQuery, state: FSMContext, fleet_id: int):
    await c.answer()
    d = await state.get_data()
    await state.clear()
    period = c.data.split(":")[1]
    async with Session() as s:
        car = await get_car(s, d["car_id"])
        r = current_rental(car)
        if d.get("rent_only") and r:
            r.end_date = today() - dt.timedelta(days=1)
            s.add(Rental(fleet_id=fleet_id, car_id=car.id, driver_id=r.driver_id, start_date=today(),
                         rent_amount=d["rent"], period=period, currency=d.get("currency", "UAH"),
                         deposit=r.deposit))
        else:
            if r:
                r.end_date = today()
            drv = (await s.execute(select(Driver).where(
                Driver.fleet_id == fleet_id, func.lower(Driver.name) == d["name"].lower()))).scalars().first()
            if drv is None:
                drv = Driver(fleet_id=fleet_id, name=d["name"], phone=d.get("phone"))
                s.add(drv)
                await s.flush()
            elif d.get("phone"):
                drv.phone = d["phone"]
            drv.active = True
            s.add(Rental(fleet_id=fleet_id, car_id=car.id, driver_id=drv.id, start_date=today(),
                         rent_amount=d["rent"], period=period, currency=d.get("currency", "UAH")))
        car.status = CarStatus.ACTIVE
        await s.commit()
    await c.message.edit_text("✅ Збережено.")
    await send_card(c.message, d["car_id"])


# ---- add car ----

class AddCar(StatesGroup):
    plate = State()
    model = State()
    owner = State()


@router.message(Command("addcar"))
async def addcar_cmd(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(AddCar.plate)
    await m.answer("➕ Номер авто (напр. КА 1234 ВС):", reply_markup=ikb([CANCEL_ROW]))


@router.callback_query(F.data == "addcar")
async def addcar_cb(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await addcar_cmd(c.message, state)


@router.message(AddCar.plate, F.text)
async def addcar_plate(m: Message, state: FSMContext):
    await state.update_data(plate=normalize_plate(m.text))
    await state.set_state(AddCar.model)
    await m.answer("Марка, модель і колір (напр. Prius Grey):")


@router.message(AddCar.model, F.text)
async def addcar_model(m: Message, state: FSMContext, fleet_id: int):
    await state.update_data(model=m.text.strip()[:80])
    await state.set_state(AddCar.owner)
    async with Session() as s:
        invs = list((await s.execute(select(Investor).where(Investor.fleet_id == fleet_id)
                                     .order_by(Investor.name))).scalars())
    rows = [[(i.name, f"own:{i.id}")] for i in invs] + [CANCEL_ROW]
    await m.answer("Чиє авто? Оберіть інвестора або напишіть ім'я нового:", reply_markup=ikb(rows))


async def _addcar_save(msg: Message, state: FSMContext, fleet_id: int, inv_id: int):
    d = await state.get_data()
    await state.clear()
    async with Session() as s:
        car = Car(fleet_id=fleet_id, investor_id=inv_id, plate=d["plate"], model=d["model"],
                  status=CarStatus.IDLE)
        s.add(car)
        await s.commit()
    await msg.answer("✅ Авто додано. Далі вкажіть водія і страховку в картці:")
    await send_card(msg, car.id)


@router.callback_query(AddCar.owner, F.data.startswith("own:"))
async def addcar_owner_cb(c: CallbackQuery, state: FSMContext, fleet_id: int):
    await c.answer()
    await _addcar_save(c.message, state, fleet_id, int(c.data.split(":")[1]))


@router.message(AddCar.owner, F.text)
async def addcar_owner_text(m: Message, state: FSMContext, fleet_id: int):
    async with Session() as s:
        inv = Investor(fleet_id=fleet_id, name=m.text.strip()[:120])
        s.add(inv)
        await s.commit()
    await _addcar_save(m, state, fleet_id, inv.id)


# ---- fallback: any text without an active dialog = search for a car ----

@router.message(F.text, ~F.text.startswith("/"))
async def search(m: Message, state: FSMContext, fleet_id: int):
    if await state.get_state():
        return
    async with Session() as s:
        found = await find_cars(s, fleet_id, m.text)
    if not found:
        return await m.answer("Не зрозумів 🤔 Скористайтеся кнопками меню або /help")
    if len(found) == 1:
        return await send_card(m, found[0].id)
    await m.answer("Знайшов кілька авто:", reply_markup=car_picker(found, "car"))
