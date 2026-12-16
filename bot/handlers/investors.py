from html import escape as e

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from ..db import Session
from ..keyboards import BTN_DEBT, BTN_INV, CANCEL_ROW, ikb
from ..models import Investor, Payout
from ..services import debtors, list_investors, statement
from ..texts import debtors_text, statement_text
from ..util import money, month_title, parse_amount, shift_month
from .common import today

router = Router(name="investors")


@router.message(F.text == BTN_DEBT)
async def debt_list(m: Message, state: FSMContext, fleet_id: int):
    await state.clear()
    async with Session() as s:
        rows = await debtors(s, fleet_id, today())
    kb = ikb([[(f"💰 {r.car.plate}", f"cpay:{r.car.id}") for r in rows[i:i + 3]]
              for i in range(0, min(len(rows), 12), 3)]) if rows else None
    await m.answer(debtors_text(rows, today()), reply_markup=kb)


async def overview(fleet_id: int, month: str):
    async with Session() as s:
        invs = await list_investors(s, fleet_id)
        sts = [await statement(s, i, month) for i in invs]
    lines = [f"📊 <b>Інвестори · {month_title(month)}</b>\n"]
    rows = []
    total = 0
    for st in sts:
        mark = "✅" if st.paid and st.remaining <= 0 else ("🟡" if st.paid else "")
        own = " (свої)" if st.investor.is_own else ""
        lines.append(f"{mark}<b>{e(st.investor.name)}</b>{own} — {len(st.lines)} авто, "
                     f"до виплати {money(st.payable)}")
        if not st.investor.is_own:
            total += st.payable
        rows.append([(f"{st.investor.name} · {money(st.payable)}", f"inv:{st.investor.id}:{month}")])
    lines.append(f"\nРазом інвесторам (без своїх): <b>{money(total)}</b>")
    lines.append(f"Комісія управління: <b>{money(sum(st.fee for st in sts))}</b>")
    rows.append([("◀️ " + month_title(shift_month(month, -1)), f"invs:{shift_month(month, -1)}"),
                 (month_title(shift_month(month, 1)) + " ▶️", f"invs:{shift_month(month, 1)}")])
    return "\n".join(lines), ikb(rows)


@router.message(F.text == BTN_INV)
async def inv_list(m: Message, state: FSMContext, fleet_id: int):
    await state.clear()
    text, kb = await overview(fleet_id, today().strftime("%Y-%m"))
    await m.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("invs:"))
async def inv_list_month(c: CallbackQuery, fleet_id: int):
    await c.answer()
    text, kb = await overview(fleet_id, c.data.split(":")[1])
    await c.message.edit_text(text, reply_markup=kb)


def _st_kb(inv_id: int, month: str, remaining: int):
    rows = []
    if remaining > 0:
        rows.append([("✅ Виплатив усе", f"pay_all:{inv_id}:{month}"),
                     ("✍️ Інша сума", f"pay_other:{inv_id}:{month}")])
    rows.append([("◀️", f"inv:{inv_id}:{shift_month(month, -1)}"),
                 ("📊 Всі інвестори", f"invs:{month}"),
                 ("▶️", f"inv:{inv_id}:{shift_month(month, 1)}")])
    return ikb(rows)


async def _show(msg: Message, inv_id: int, month: str, edit=True):
    async with Session() as s:
        inv = await s.get(Investor, inv_id)
        st = await statement(s, inv, month)
    text = statement_text(st) + "\n\n<i>Цей звіт можна переслати інвестору.</i>"
    kb = _st_kb(inv_id, month, st.remaining if not inv.is_own else 0)
    if edit:
        await msg.edit_text(text, reply_markup=kb)
    else:
        await msg.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("inv:"))
async def inv_show(c: CallbackQuery):
    await c.answer()
    _, inv_id, month = c.data.split(":")
    await _show(c.message, int(inv_id), month)


async def _record_payout(fleet_id: int, inv_id: int, month: str, amount: int, uid: int):
    async with Session() as s:
        inv = await s.get(Investor, inv_id)
        st = await statement(s, inv, month)
        s.add(Payout(fleet_id=fleet_id, investor_id=inv_id, month=month, income=st.income,
                     expenses=st.expenses, fee=st.fee, amount=amount, paid_at=today(), created_by=uid))
        await s.commit()


@router.callback_query(F.data.startswith("pay_all:"))
async def pay_all(c: CallbackQuery, fleet_id: int):
    _, inv_id, month = c.data.split(":")
    async with Session() as s:
        inv = await s.get(Investor, int(inv_id))
        st = await statement(s, inv, month)
    await _record_payout(fleet_id, int(inv_id), month, st.remaining, c.from_user.id)
    await c.answer(f"Записано: {money(st.remaining)}", show_alert=True)
    await _show(c.message, int(inv_id), month)


class PayoutFlow(StatesGroup):
    amount = State()


@router.callback_query(F.data.startswith("pay_other:"))
async def pay_other(c: CallbackQuery, state: FSMContext):
    await c.answer()
    _, inv_id, month = c.data.split(":")
    await state.set_state(PayoutFlow.amount)
    await state.update_data(inv_id=int(inv_id), month=month)
    await c.message.answer("Скільки виплатили інвестору? Напишіть суму.", reply_markup=ikb([CANCEL_ROW]))


@router.message(PayoutFlow.amount, F.text)
async def pay_other_amount(m: Message, state: FSMContext, fleet_id: int):
    amt = parse_amount(m.text)
    if not amt:
        return await m.answer("Напишіть суму числом")
    d = await state.get_data()
    await state.clear()
    await _record_payout(fleet_id, d["inv_id"], d["month"], amt, m.from_user.id)
    await m.answer(f"✅ Виплату {money(amt)} записано.")
    await _show(m, d["inv_id"], d["month"], edit=False)
