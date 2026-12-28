"""Manager side of what drivers send: confirm or reject payments, answer about car problems."""
import datetime as dt
import logging
from html import escape as e

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select, update
from sqlalchemy.orm import selectinload

from ..alerts import recipients
from ..db import Session
from ..keyboards import CANCEL_ROW, NOT_MENU, ikb
from ..models import CarIssue, ClaimStatus, IssueStatus, Payment, PaymentClaim, PayMethod
from ..texts import fmt_date
from ..util import is_usd, money, parse_amount

log = logging.getLogger(__name__)
router = Router(name="driver_requests")


async def _notify(bot: Bot, tg_id: int, text: str):
    try:
        await bot.send_message(tg_id, text)
    except Exception as ex:  # the driver blocked the bot
        log.warning("message to driver %s failed: %s", tg_id, ex)


async def _send_file(bot: Bot, tg_id: int, ref: str, caption: str | None = None, kb=None):
    kind, file_id = ref.split(":", 1)
    send = bot.send_photo if kind == "p" else bot.send_document
    await send(tg_id, file_id, caption=caption, reply_markup=kb)


async def _send_to(bot: Bot, ids, text: str, kb, files: list[str]) -> int:
    """First file carries the text and buttons. Returns how many people received it."""
    sent = 0
    for tg_id in ids:
        try:
            if files:
                await _send_file(bot, tg_id, files[0], text, kb)
            else:
                await bot.send_message(tg_id, text, reply_markup=kb)
            sent += 1
            for ref in files[1:]:
                await _send_file(bot, tg_id, ref)
        except Exception as ex:
            log.warning("driver request to %s failed: %s", tg_id, ex)
    return sent


async def _drop_buttons(c: CallbackQuery):
    try:
        await c.message.edit_reply_markup(reply_markup=None)
    except Exception:  # too old to edit
        pass


def _who(x: PaymentClaim | CarIssue) -> str:
    phone = f" · {e(x.driver.phone)}" if x.driver.phone else ""
    return f"🚗 <b>{e(x.car.plate)}</b> {e(x.car.model)}\nВодій: {e(x.driver.name)}{phone}"


# ---- payments ----

async def _claim(s, claim_id: int) -> PaymentClaim | None:
    return (await s.execute(select(PaymentClaim).where(PaymentClaim.id == claim_id).options(
        selectinload(PaymentClaim.car), selectinload(PaymentClaim.driver)))).scalars().first()


async def send_claim(bot: Bot, claim_id: int, to: int | None = None) -> int:
    async with Session() as s:
        cl = await _claim(s, claim_id)
        # The manager may have written the same money down already.
        same = (await s.execute(select(Payment).where(
            Payment.car_id == cl.car_id, Payment.date >= cl.date - dt.timedelta(days=3))
            .order_by(Payment.date.desc(), Payment.id.desc()).limit(1))).scalars().first()
    how = "💳 картка" if cl.method == PayMethod.CARD else "💵 готівка"
    note = " · без чека" if cl.method == PayMethod.CARD and not cl.receipt else ""
    text = (f"💰 <b>Водій повідомляє про оплату</b>\n{_who(cl)}\n"
            f"<b>{money(cl.amount, cl.currency)}</b> · {how}{note} · {fmt_date(cl.date)}")
    if same:
        text += (f"\n\n⚠️ По цьому авто вже записано {money(same.amount, same.currency)} за {fmt_date(same.date)}. "
                 "Якщо це ті самі гроші, натисніть «Вже записано».")
    rows = [[("✅ Підтвердити", f"cl_ok:{cl.id}"), ("❌ Не отримав", f"cl_no:{cl.id}")],
            [("✍️ Інша сума", f"cl_amt:{cl.id}")]]
    if same:
        rows[1].append(("☑️ Вже записано", f"cl_dup:{cl.id}:{same.id}"))
    ids = [to] if to else await recipients(cl.fleet_id)
    return await _send_to(bot, ids, text, ikb(rows), [cl.receipt] if cl.receipt else [])


async def _decide(claim_id: int, uid: int, status: str) -> bool:
    """Only the first decision counts: several managers get the same request."""
    async with Session() as s:
        n = (await s.execute(update(PaymentClaim).where(
            PaymentClaim.id == claim_id, PaymentClaim.status == ClaimStatus.PENDING)
            .values(status=status, decided_by=uid))).rowcount
        await s.commit()
    return n == 1


async def _confirm(claim_id: int, uid: int, amount: int | None = None, currency: str | None = None):
    """Turns the claim into a payment, both in one transaction. None if already decided."""
    async with Session() as s:
        n = (await s.execute(update(PaymentClaim).where(
            PaymentClaim.id == claim_id, PaymentClaim.status == ClaimStatus.PENDING)
            .values(status=ClaimStatus.CONFIRMED, decided_by=uid))).rowcount
        if n != 1:
            return None
        cl = await _claim(s, claim_id)
        p = Payment(fleet_id=cl.fleet_id, car_id=cl.car_id, driver_id=cl.driver_id, date=cl.date,
                    amount=amount or cl.amount, currency=currency or cl.currency, method=cl.method,
                    source="driver", created_by=uid)
        s.add(p)
        await s.flush()
        cl.payment_id = p.id
        await s.commit()
    return cl, p


async def _already(c: CallbackQuery, claim_id: int):
    async with Session() as s:
        cl = await s.get(PaymentClaim, claim_id)
    word = {ClaimStatus.CONFIRMED: "вже підтверджена", ClaimStatus.REJECTED: "вже відхилена",
            ClaimStatus.CANCELLED: "відкликана"}.get(cl.status if cl else None, "вже не актуальна")
    await c.answer(f"Ця оплата {word}.", show_alert=True)
    await _drop_buttons(c)


async def _confirmed(msg: Message, bot: Bot, cl: PaymentClaim, p: Payment):
    await msg.answer(f"✅ Оплату записано\n🚗 <b>{e(cl.car.plate)}</b> {e(cl.car.model)}\n"
                     f"{money(p.amount, p.currency)} · {fmt_date(p.date)}",
                     reply_markup=ikb([[("↩️ Скасувати запис", f"undo:pay:{p.id}"),
                                        ("🚗 Картка авто", f"car:{cl.car_id}")]]))
    await _notify(bot, cl.tg_id, f"✅ Оплату {money(p.amount, p.currency)} зараховано. Дякуємо!")


# The three decisions below are also used by the web panel. False: somebody has already decided.

async def confirm_claim(bot: Bot, claim_id: int, uid: int) -> bool:
    res = await _confirm(claim_id, uid)
    if res:
        cl, p = res
        await _notify(bot, cl.tg_id, f"✅ Оплату {money(p.amount, p.currency)} зараховано. Дякуємо!")
    return bool(res)


async def duplicate_claim(bot: Bot, claim_id: int, payment_id: int, uid: int) -> bool:
    if not await _decide(claim_id, uid, ClaimStatus.CONFIRMED):
        return False
    async with Session() as s:
        cl = await s.get(PaymentClaim, claim_id)
        p = await s.get(Payment, payment_id)
        cl.payment_id = payment_id
        await s.commit()
    amount = money(p.amount, p.currency) if p else money(cl.amount, cl.currency)
    await _notify(bot, cl.tg_id, f"✅ Оплату {amount} зараховано. Дякуємо!")
    return True


async def reject_claim(bot: Bot, claim_id: int, uid: int) -> bool:
    if not await _decide(claim_id, uid, ClaimStatus.REJECTED):
        return False
    async with Session() as s:
        cl = await s.get(PaymentClaim, claim_id)
    await _notify(bot, cl.tg_id, f"❌ Менеджер не підтвердив оплату {money(cl.amount, cl.currency)} "
                                 f"від {fmt_date(cl.date)}. Зв'яжіться з ним, будь ласка.")
    return True


async def close_issue(bot: Bot, issue_id: int) -> bool:
    async with Session() as s:
        x = await _issue(s, issue_id)
        if not x or x.status == IssueStatus.DONE:
            return False
        x.status = IssueStatus.DONE
        await s.commit()
    await _notify(bot, x.tg_id, f"✅ Проблему вирішено: «{e(x.text[:80])}»")
    return True


@router.callback_query(F.data.startswith("cl_ok:"))
async def claim_ok(c: CallbackQuery, bot: Bot):
    claim_id = int(c.data.split(":")[1])
    res = await _confirm(claim_id, c.from_user.id)
    if not res:
        return await _already(c, claim_id)
    await c.answer("Зараховано")
    await _drop_buttons(c)
    await _confirmed(c.message, bot, *res)


@router.callback_query(F.data.startswith("cl_dup:"))
async def claim_dup(c: CallbackQuery, bot: Bot):
    """The manager had already recorded this payment by hand: tell the driver, add nothing."""
    _, claim_id, payment_id = c.data.split(":")
    if not await duplicate_claim(bot, int(claim_id), int(payment_id), c.from_user.id):
        return await _already(c, int(claim_id))
    await c.answer("Готово, другого запису не буде", show_alert=True)
    await _drop_buttons(c)


@router.callback_query(F.data.startswith("cl_no:"))
async def claim_no(c: CallbackQuery, bot: Bot):
    claim_id = int(c.data.split(":")[1])
    if not await reject_claim(bot, claim_id, c.from_user.id):
        return await _already(c, claim_id)
    await c.answer("Відхилено, водія повідомлено")
    await _drop_buttons(c)
    await c.message.answer("❌ Оплату не зараховано, водія повідомлено.")


class ClaimAmount(StatesGroup):
    amount = State()


@router.callback_query(F.data.startswith("cl_amt:"))
async def claim_amount(c: CallbackQuery, state: FSMContext):
    claim_id = int(c.data.split(":")[1])
    async with Session() as s:
        cl = await s.get(PaymentClaim, claim_id)
    if not cl or cl.status != ClaimStatus.PENDING:
        return await _already(c, claim_id)
    await c.answer()
    await state.clear()
    await state.set_state(ClaimAmount.amount)
    await state.update_data(claim_id=claim_id, currency=cl.currency)
    await c.message.answer(f"Водій вказав {money(cl.amount, cl.currency)}. Скільки отримали насправді?",
                           reply_markup=ikb([CANCEL_ROW]))


@router.message(ClaimAmount.amount, F.text, NOT_MENU)
async def claim_amount_text(m: Message, state: FSMContext, bot: Bot):
    amt = parse_amount(m.text)
    if not amt or amt > 1_000_000:
        return await m.answer("Напишіть суму числом, напр. 6000")
    d = await state.get_data()
    await state.clear()
    res = await _confirm(d["claim_id"], m.from_user.id, amt, "USD" if is_usd(m.text) else d["currency"])
    if not res:
        return await m.answer("Ця оплата вже опрацьована або відкликана водієм.")
    await _confirmed(m, bot, *res)


async def claim_payment_undone(bot: Bot, payment_id: int):
    """The manager deleted a payment the driver was told about."""
    async with Session() as s:
        cl = (await s.execute(select(PaymentClaim).where(
            PaymentClaim.payment_id == payment_id, PaymentClaim.status == ClaimStatus.CONFIRMED))).scalars().first()
        if not cl:
            return
        cl.status = ClaimStatus.CANCELLED
        await s.commit()
    await _notify(bot, cl.tg_id, f"↩️ Менеджер скасував зарахування оплати {money(cl.amount, cl.currency)} "
                                 f"від {fmt_date(cl.date)}. Якщо це помилка, зв'яжіться з ним.")


# ---- car problems ----

async def _issue(s, issue_id: int) -> CarIssue | None:
    return (await s.execute(select(CarIssue).where(CarIssue.id == issue_id).options(
        selectinload(CarIssue.car), selectinload(CarIssue.driver)))).scalars().first()


def _issue_kb(x: CarIssue):
    rows = [[("✅ Вирішено", f"iss_done:{x.id}"), ("🔧 Записати витрату", f"cexp:{x.car_id}")]]
    if x.status == IssueStatus.NEW:
        rows.insert(0, [("👌 Прийняв, водію повідомити", f"iss_seen:{x.id}")])
    return ikb(rows)


async def send_issue(bot: Bot, issue_id: int, to: int | None = None) -> int:
    async with Session() as s:
        x = await _issue(s, issue_id)
    text = f"🛠 <b>Проблема з авто</b> · {fmt_date(x.date)}\n{_who(x)}\n\n{e(x.text)}"
    ids = [to] if to else await recipients(x.fleet_id)
    return await _send_to(bot, ids, text, _issue_kb(x), (x.photos or "").split())


async def send_issue_photo(bot: Bot, issue_id: int, ref: str):
    """One more photo of an album whose first photo was already sent."""
    async with Session() as s:
        x = await _issue(s, issue_id)
    for tg_id in await recipients(x.fleet_id):
        try:
            await _send_file(bot, tg_id, ref, f"🛠 {e(x.car.plate)}: ще фото")
        except Exception as ex:
            log.warning("issue photo to %s failed: %s", tg_id, ex)


@router.callback_query(F.data.startswith("iss_seen:"))
async def issue_seen(c: CallbackQuery, bot: Bot):
    async with Session() as s:
        x = await _issue(s, int(c.data.split(":")[1]))
        fresh = x is not None and x.status == IssueStatus.NEW
        if fresh:
            x.status = IssueStatus.SEEN
            await s.commit()
    await c.answer("Водія повідомлено" if fresh else "Вже прийнято раніше")
    if not x or x.status == IssueStatus.DONE:
        return await _drop_buttons(c)
    try:
        await c.message.edit_reply_markup(reply_markup=_issue_kb(x))
    except Exception:
        pass
    if fresh:
        await _notify(bot, x.tg_id, f"👌 Менеджер прийняв ваше повідомлення: «{e(x.text[:80])}»")


@router.callback_query(F.data.startswith("iss_done:"))
async def issue_done(c: CallbackQuery, bot: Bot):
    fresh = await close_issue(bot, int(c.data.split(":")[1]))
    await c.answer("Закрито, водія повідомлено" if fresh else "Вже закрито раніше")
    await _drop_buttons(c)
