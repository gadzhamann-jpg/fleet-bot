"""What a driver sees: own car and rent, 'I have paid', problems with the car."""
from html import escape as e

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, KeyboardButton, Message, ReplyKeyboardMarkup
from sqlalchemy import update

from ..db import Session
from ..keyboards import CANCEL_ROW, METHOD_KB, amount_kb, ikb
from ..models import CarIssue, ClaimStatus, Driver, Fleet, IssueStatus, PayMethod, PaymentClaim
from ..services import RentStatus, driver_payments, driver_rentals, open_issues, pending_claims, rent_status
from ..texts import METHOD, PERIOD, fmt_date
from ..util import is_usd, money, parse_amount
from .common import today
from .driver_requests import send_claim, send_issue, send_issue_photo

router = Router(name="driver_view")

BTN_CAR = "🚗 Моє авто"
BTN_PAID = "✅ Я оплатив"
BTN_ISSUE = "🛠 Проблема з авто"
BTN_HISTORY = "🧾 Мої оплати"

DRIVER_MENU = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text=BTN_CAR), KeyboardButton(text=BTN_PAID)],
              [KeyboardButton(text=BTN_ISSUE), KeyboardButton(text=BTN_HISTORY)]],
    resize_keyboard=True, is_persistent=True)
PAY_KB = ikb([[(BTN_PAID, "d_pay")]])
MAX_PHOTOS = 5
NO_CAR = "Зараз за вами не записано авто. Якщо це помилка, напишіть менеджеру."


class DriverPay(StatesGroup):
    car = State()
    amount = State()
    method = State()
    receipt = State()


class DriverIssue(StatesGroup):
    car = State()
    collect = State()


class LoosePhoto(StatesGroup):
    choose = State()


def welcome_text(name: str) -> str:
    return (f"Вітаю, {e(name)}! Тут усе про вашу оренду.\n\n"
            f"{BTN_CAR} — оренда і дата наступної оплати\n"
            f"{BTN_PAID} — повідомити про оплату, можна з чеком\n"
            f"{BTN_ISSUE} — описати поломку й додати фото\n"
            f"{BTN_HISTORY} — які оплати зараховано")


# ---- texts ----

def _due_line(st: RentStatus, show_debt: bool) -> str:
    if st.due is None:
        return "🔧 Авто на СТО"
    if st.overdue_days < 0:
        return f"Наступна оплата: <b>{fmt_date(st.due)}</b>"
    if st.overdue_days == 0:
        return "🟡 <b>Сьогодні день оплати</b>"
    if not show_debt:
        return f"Дата оплати: <b>{fmt_date(st.due)}</b>"
    line = f"🔴 Оплату прострочено з {fmt_date(st.due)}"
    return line + (f"\nДо сплати: <b>{money(st.owed, st.rental.currency)}</b>" if st.owed else "")


async def home_text(driver_id: int, fleet_id: int) -> str:
    """The 'my car' screen. The manager can preview it too."""
    parts = []
    async with Session() as s:
        fleet = await s.get(Fleet, fleet_id)
        for r in await driver_rentals(s, driver_id):
            st = await rent_status(s, r, today())
            lines = [f"🚗 <b>{e(r.car.model)}</b> · {e(r.car.plate)}"]
            if r.rent_amount:
                lines.append(f"Оренда: {money(r.rent_amount, r.currency)}/{PERIOD.get(r.period, r.period)}")
            lines.append(_due_line(st, fleet.driver_show_debt))
            if st.last:
                lines.append(f"Остання оплата: {fmt_date(st.last.date)}, {money(st.last.amount, st.last.currency)}")
            if r.car.insurance_until:
                lines.append(f"Страховка до: {fmt_date(r.car.insurance_until)}")
            parts.append("\n".join(lines))
        claims = await pending_claims(s, fleet_id, driver_id)
        issues = await open_issues(s, fleet_id, driver_id)
    if not parts:
        parts.append(NO_CAR)
    if claims:
        parts.append("\n".join(f"⏳ {money(c.amount, c.currency)} від {fmt_date(c.date)}: "
                               "чекає підтвердження менеджера" for c in claims))
    if issues:
        parts.append("\n".join(f"🛠 {e(x.text[:80])}: "
                               f"{'менеджер прийняв' if x.status == IssueStatus.SEEN else 'надіслано'}"
                               for x in issues))
    if fleet.driver_card:
        parts.append(f"💳 Картка для оплати: <code>{e(fleet.driver_card)}</code>")
    return "\n\n".join(parts)


def reminder_text(st: RentStatus, fleet: Fleet) -> str:
    r = st.rental
    car = f"🚗 {e(r.car.model)} · {e(r.car.plate)}"
    amount = f": {money(r.rent_amount, r.currency)}" if r.rent_amount else ""
    if st.overdue_days < 0:
        text = f"🔔 Завтра оплата оренди{amount}\n{car}"
    elif st.overdue_days == 0:
        text = f"🔔 Сьогодні оплата оренди{amount}\n{car}"
    else:
        text = f"🔔 Нагадуємо про оплату оренди\n{car}\n{_due_line(st, fleet.driver_show_debt)}"
    if fleet.driver_card:
        text += f"\n💳 Картка: <code>{e(fleet.driver_card)}</code>"
    return text + "\n\nВже оплатили? Натисніть кнопку нижче."


# ---- menu ----

@router.message(CommandStart())
@router.message(Command("help"))
async def start(m: Message, state: FSMContext, driver_id: int, fleet_id: int):
    await state.clear()
    async with Session() as s:
        d = await s.get(Driver, driver_id)
    await m.answer(welcome_text(d.name), reply_markup=DRIVER_MENU)
    await m.answer(await home_text(driver_id, fleet_id))


@router.message(Command("myid"))
async def myid(m: Message):
    await m.answer(f"Ваш Telegram ID: <code>{m.from_user.id}</code>")


@router.message(Command("cancel"))
async def cancel_msg(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Скасовано.", reply_markup=DRIVER_MENU)


@router.callback_query(F.data == "cancel")
async def cancel_cb(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.clear()
    await c.message.edit_text("✖️ Скасовано.")


@router.message(F.text == BTN_CAR)
async def my_car(m: Message, state: FSMContext, driver_id: int, fleet_id: int):
    await state.clear()
    await m.answer(await home_text(driver_id, fleet_id))


@router.message(F.text == BTN_HISTORY)
async def history(m: Message, state: FSMContext, driver_id: int, fleet_id: int):
    await state.clear()
    async with Session() as s:
        ps = await driver_payments(s, driver_id)
        claims = await pending_claims(s, fleet_id, driver_id)
    lines = ["🧾 <b>Ваші оплати</b>"]
    lines += [f"⏳ {fmt_date(c.date)} · {money(c.amount, c.currency)} · чекає підтвердження" for c in claims]
    lines += [f"{METHOD.get(p.method, '')} {fmt_date(p.date)} · {money(p.amount, p.currency)} · {e(p.car.plate)}"
              for p in ps]
    if len(lines) == 1:
        lines.append("Поки немає записаних оплат.")
    await m.answer("\n".join(lines))


# Before the dialogs below, so that menu buttons work in the middle of them.
@router.message(F.text == BTN_ISSUE)
async def issue_msg(m: Message, state: FSMContext, driver_id: int):
    await _issue_start(m, state, driver_id)


@router.message(F.text == BTN_PAID)
async def pay_msg(m: Message, state: FSMContext, driver_id: int, fleet_id: int):
    await _pay_start(m, state, driver_id, fleet_id)


# ---- choosing the car (usually there is just one) ----

async def _rental(driver_id: int, car_id: int):
    async with Session() as s:
        return next((r for r in await driver_rentals(s, driver_id) if r.car_id == car_id), None)


async def _pick_car(msg: Message, state: FSMContext, driver_id: int, prefix: str, wait: State):
    """The only car's id, or None after asking which one / saying there is none."""
    async with Session() as s:
        rentals = await driver_rentals(s, driver_id)
    if len(rentals) == 1:
        return rentals[0].car_id
    if not rentals:
        await state.clear()
        await msg.answer(NO_CAR)
        return None
    await state.set_state(wait)
    await msg.answer("Яке авто?", reply_markup=ikb(
        [[(f"{r.car.model} · {r.car.plate}", f"{prefix}:{r.car_id}")] for r in rentals] + [CANCEL_ROW]))
    return None


# ---- "I have paid" ----

async def _pay_start(msg: Message, state: FSMContext, driver_id: int, fleet_id: int, receipt: str | None = None):
    await state.clear()
    async with Session() as s:
        claims = await pending_claims(s, fleet_id, driver_id)
    if claims:
        c = claims[0]
        return await msg.answer(
            f"⏳ Оплата {money(c.amount, c.currency)} від {fmt_date(c.date)} ще чекає підтвердження менеджера.\n"
            "Якщо помилилися, відкличте її й надішліть нову.",
            reply_markup=ikb([[("🗑 Відкликати", f"d_uncl:{c.id}")]]))
    if receipt:
        await state.update_data(receipt=receipt)
    car_id = await _pick_car(msg, state, driver_id, "d_pcar", DriverPay.car)
    if car_id:
        await _ask_amount(msg, state, driver_id, car_id)


async def _ask_amount(msg: Message, state: FSMContext, driver_id: int, car_id: int, currency: str | None = None,
                      edit=False):
    r = await _rental(driver_id, car_id)
    if not r:
        await state.clear()
        return await msg.answer(NO_CAR)
    cur = currency or r.currency
    await state.set_state(DriverPay.amount)
    await state.update_data(car_id=car_id, currency=cur)
    suggest = [r.rent_amount, r.rent_amount * 2] if r.currency == cur else []
    # hryvnia cars pay in hryvnias; dollar cars may pay either way
    extra = None
    if r.currency == "USD":
        extra = ("💱 Оплатив у гривнях", "cur:UAH") if cur == "USD" else ("💱 Оплатив у доларах", "cur:USD")
    text = f"🚗 {e(r.car.model)} · {e(r.car.plate)}\n\nСкільки ви оплатили{' у доларах' if cur == 'USD' else ''}?"
    await (msg.edit_text if edit else msg.answer)(text, reply_markup=amount_kb(suggest, cur, extra=extra))


@router.callback_query(F.data == "d_pay")
async def pay_cb(c: CallbackQuery, state: FSMContext, driver_id: int, fleet_id: int):
    await c.answer()
    await _pay_start(c.message, state, driver_id, fleet_id)


@router.callback_query(F.data.startswith("d_uncl:"))
async def withdraw(c: CallbackQuery, driver_id: int):
    async with Session() as s:
        done = (await s.execute(update(PaymentClaim).where(
            PaymentClaim.id == int(c.data.split(":")[1]), PaymentClaim.driver_id == driver_id,
            PaymentClaim.status == ClaimStatus.PENDING).values(status=ClaimStatus.CANCELLED))).rowcount
        await s.commit()
    await c.answer()
    await c.message.edit_text("🗑 Відкликано. Можна надіслати нову оплату." if done
                              else "Менеджер уже опрацював цю оплату.")


@router.callback_query(DriverPay.car, F.data.startswith("d_pcar:"))
async def pay_car(c: CallbackQuery, state: FSMContext, driver_id: int):
    await c.answer()
    await _ask_amount(c.message, state, driver_id, int(c.data.split(":")[1]), edit=True)


@router.callback_query(DriverPay.amount, F.data.startswith("cur:"))
async def pay_currency(c: CallbackQuery, state: FSMContext, driver_id: int):
    await c.answer()
    car_id = (await state.get_data())["car_id"]
    await _ask_amount(c.message, state, driver_id, car_id, currency=c.data.split(":")[1], edit=True)


@router.callback_query(DriverPay.amount, F.data == "amt_other")
async def pay_other(c: CallbackQuery):
    await c.answer()
    await c.message.edit_text("✍️ Напишіть суму, наприклад <code>4250</code>", reply_markup=ikb([CANCEL_ROW]))


@router.callback_query(DriverPay.amount, F.data.startswith("amt:"))
async def pay_amount_cb(c: CallbackQuery, state: FSMContext, driver_id: int, fleet_id: int, bot: Bot):
    await c.answer()
    await state.update_data(amount=int(c.data.split(":")[1]))
    await _ask_method(c.message, state, driver_id, fleet_id, bot, c.from_user.id)


@router.message(DriverPay.amount, F.text)
async def pay_amount_text(m: Message, state: FSMContext, driver_id: int, fleet_id: int, bot: Bot):
    amt = parse_amount(m.text)
    if not amt or amt > 1_000_000:
        return await m.answer("Напишіть суму числом, наприклад 6000")
    if is_usd(m.text):
        await state.update_data(currency="USD")
    await state.update_data(amount=amt)
    await _ask_method(m, state, driver_id, fleet_id, bot, m.from_user.id)


async def _ask_method(msg: Message, state: FSMContext, driver_id: int, fleet_id: int, bot: Bot, uid: int):
    d = await state.get_data()
    if d.get("receipt"):  # started from a receipt photo
        await state.update_data(method=PayMethod.CARD)
        return await _save_claim(msg, state, driver_id, fleet_id, bot, uid)
    await state.set_state(DriverPay.method)
    await msg.answer(f"Сума: <b>{money(d['amount'], d['currency'])}</b>\nЯк оплатили?", reply_markup=METHOD_KB)


@router.callback_query(DriverPay.method, F.data.in_({"m:cash", "m:card"}))
async def pay_method(c: CallbackQuery, state: FSMContext, driver_id: int, fleet_id: int, bot: Bot):
    await c.answer()
    method = c.data.split(":")[1]
    await state.update_data(method=method)
    if method == PayMethod.CASH:
        return await _save_claim(c.message, state, driver_id, fleet_id, bot, c.from_user.id)
    await state.set_state(DriverPay.receipt)
    await c.message.edit_text("📎 Надішліть скриншот або фото чека.",
                              reply_markup=ikb([[("Без чека ➡️", "d_noreceipt")], CANCEL_ROW]))


@router.message(DriverPay.receipt, F.photo | F.document)
async def pay_receipt(m: Message, state: FSMContext, driver_id: int, fleet_id: int, bot: Bot):
    await state.update_data(receipt=_file_ref(m))
    await _save_claim(m, state, driver_id, fleet_id, bot, m.from_user.id)


@router.callback_query(DriverPay.receipt, F.data == "d_noreceipt")
async def pay_no_receipt(c: CallbackQuery, state: FSMContext, driver_id: int, fleet_id: int, bot: Bot):
    await c.answer()
    await _save_claim(c.message, state, driver_id, fleet_id, bot, c.from_user.id)


async def _save_claim(msg: Message, state: FSMContext, driver_id: int, fleet_id: int, bot: Bot, uid: int):
    d = await state.get_data()
    await state.clear()
    if not await _rental(driver_id, d["car_id"]):
        return await msg.answer(NO_CAR)
    async with Session() as s:
        claim = PaymentClaim(fleet_id=fleet_id, car_id=d["car_id"], driver_id=driver_id, tg_id=uid, date=today(),
                             amount=d["amount"], currency=d["currency"], method=d["method"],
                             receipt=d.get("receipt"))
        s.add(claim)
        await s.commit()
    delivered = await send_claim(bot, claim.id)
    text = f"⏳ Записав: {money(claim.amount, claim.currency)}. "
    text += ("Повідомлю, коли менеджер підтвердить." if delivered
             else "Але повідомити менеджера не вдалося, зателефонуйте йому, будь ласка.")
    await msg.answer(text, reply_markup=DRIVER_MENU)


# ---- problem with the car ----

def _file_ref(m: Message) -> str:
    return f"p:{m.photo[-1].file_id}" if m.photo else f"d:{m.document.file_id}"


async def _issue_start(msg: Message, state: FSMContext, driver_id: int, photos: list[str] = ()):
    await state.clear()
    await state.update_data(photos=list(photos))
    car_id = await _pick_car(msg, state, driver_id, "d_icar", DriverIssue.car)
    if car_id:
        await _ask_issue(msg, state, car_id)


async def _ask_issue(msg: Message, state: FSMContext, car_id: int):
    await state.set_state(DriverIssue.collect)
    await state.update_data(car_id=car_id)
    has_photo = (await state.get_data()).get("photos")
    await msg.answer("🛠 Опишіть, що сталося." + ("" if has_photo else " Можна одразу надіслати фото з підписом."),
                     reply_markup=ikb([CANCEL_ROW]))


@router.callback_query(DriverIssue.car, F.data.startswith("d_icar:"))
async def issue_car(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await _ask_issue(c.message, state, int(c.data.split(":")[1]))


@router.message(DriverIssue.collect, F.photo | F.document)
async def issue_photo(m: Message, state: FSMContext, driver_id: int, fleet_id: int, bot: Bot):
    d = await state.get_data()
    photos = (d.get("photos") or [])[:MAX_PHOTOS - 1] + [_file_ref(m)]
    text = m.caption or d.get("text")
    same_album = m.media_group_id and d.get("album") == m.media_group_id
    await state.update_data(photos=photos, text=text, album=m.media_group_id)
    if text:
        return await _save_issue(m, state, driver_id, fleet_id, bot, m.from_user.id)
    if not same_album:
        await m.answer("Фото є. Тепер напишіть кількома словами, що сталося.", reply_markup=ikb([CANCEL_ROW]))


@router.message(DriverIssue.collect, F.text)
async def issue_text(m: Message, state: FSMContext, driver_id: int, fleet_id: int, bot: Bot):
    d = await state.get_data()
    text = f"{d['text']}\n{m.text}" if d.get("text") else m.text
    await state.update_data(text=text)
    if d.get("photos"):
        return await _save_issue(m, state, driver_id, fleet_id, bot, m.from_user.id)
    await m.answer("📷 Додайте фото, якщо є.", reply_markup=ikb([[("Надіслати без фото ➡️", "d_nophoto")], CANCEL_ROW]))


@router.callback_query(DriverIssue.collect, F.data == "d_nophoto")
async def issue_no_photo(c: CallbackQuery, state: FSMContext, driver_id: int, fleet_id: int, bot: Bot):
    await c.answer()
    if (await state.get_data()).get("text"):
        await _save_issue(c.message, state, driver_id, fleet_id, bot, c.from_user.id)


async def _save_issue(msg: Message, state: FSMContext, driver_id: int, fleet_id: int, bot: Bot, uid: int):
    d = await state.get_data()
    await state.clear()
    if not await _rental(driver_id, d["car_id"]):
        return await msg.answer(NO_CAR)
    async with Session() as s:
        x = CarIssue(fleet_id=fleet_id, car_id=d["car_id"], driver_id=driver_id, tg_id=uid, date=today(),
                     text=d["text"].strip()[:700], photos="\n".join(d.get("photos") or []) or None)
        s.add(x)
        await s.commit()
    if d.get("album"):  # the rest of the album arrives as separate messages
        await state.update_data(sent_album=d["album"], issue_id=x.id)
    delivered = await send_issue(bot, x.id)
    await msg.answer("✅ Надіслав менеджеру. Напишу, коли він відповість." if delivered
                     else "Записав, але повідомити менеджера не вдалося. Зателефонуйте йому, будь ласка.",
                     reply_markup=DRIVER_MENU)


# ---- a photo sent without pressing any button ----

@router.message(StateFilter(None, LoosePhoto.choose), F.photo | F.document)
async def loose_photo(m: Message, state: FSMContext, bot: Bot):
    d = await state.get_data()
    if m.media_group_id and d.get("sent_album") == m.media_group_id:
        return await _add_issue_photo(bot, d["issue_id"], _file_ref(m))
    if m.media_group_id and d.get("album") == m.media_group_id:
        return await state.update_data(photos=(d["photos"] + [_file_ref(m)])[:MAX_PHOTOS])
    await state.set_state(LoosePhoto.choose)
    await state.set_data({"photos": [_file_ref(m)], "album": m.media_group_id})
    await m.answer("Що на фото?", reply_markup=ikb(
        [[("🧾 Чек про оплату", "d_loose:pay"), (BTN_ISSUE, "d_loose:issue")], CANCEL_ROW]))


async def _add_issue_photo(bot: Bot, issue_id: int, ref: str):
    async with Session() as s:
        x = await s.get(CarIssue, issue_id)
        photos = (x.photos or "").split()
        if len(photos) >= MAX_PHOTOS:
            return
        x.photos = "\n".join(photos + [ref])
        await s.commit()
    await send_issue_photo(bot, issue_id, ref)


@router.callback_query(LoosePhoto.choose, F.data.startswith("d_loose:"))
async def loose_choice(c: CallbackQuery, state: FSMContext, driver_id: int, fleet_id: int):
    await c.answer()
    photos = (await state.get_data())["photos"]
    if c.data.endswith("pay"):
        await _pay_start(c.message, state, driver_id, fleet_id, receipt=photos[0])
    else:
        await _issue_start(c.message, state, driver_id, photos)


# ---- anything else ----

@router.message()
async def fallback(m: Message, state: FSMContext):
    if await state.get_state():
        return await m.answer("Скористайтеся кнопками вище або надішліть текст чи фото. Скасувати: /cancel")
    await m.answer("Оберіть дію в меню нижче 👇", reply_markup=DRIVER_MENU)


@router.callback_query()
async def fallback_cb(c: CallbackQuery):
    await c.answer("Ця кнопка вже не діє. Почніть з меню нижче.")
