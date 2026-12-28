"""Excel file for one month."""
from __future__ import annotations

import io

from aiohttp import web
from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from ..db import Session
from ..models import EXPENSE_CATEGORIES, Expense, Payment, Payout
from ..services import list_investors, statement
from ..util import month_bounds, month_title
from .keys import FLEET


def add_sheet(wb: Workbook, title: str, head: list[str], rows: list[list], total_cols: tuple[int, ...] = ()):
    ws = wb.create_sheet(title)
    ws.append(head)
    for row in rows:
        ws.append(row)
    for row in ws.iter_rows(min_row=2):
        for c in row:
            if c.data_type == "f":  # text typed by a driver must not become a formula
                c.data_type = "s"
            elif isinstance(c.value, int):
                c.number_format = "#,##0"
            elif c.is_date:
                c.number_format = "DD.MM.YYYY"
    if rows and total_cols:
        n = len(rows) + 1
        ws.cell(n + 1, 1, "Разом")
        for col in total_cols:
            letter = get_column_letter(col)
            ws.cell(n + 1, col, f"=SUM({letter}2:{letter}{n})").number_format = "#,##0"
        for c in ws[n + 1]:
            c.font = Font(bold=True)
    for c in ws[1]:
        c.font = Font(bold=True)
    for i, col in enumerate(ws.columns, 1):
        width = max(len(str(c.value)) for c in col if c.value is not None and c.data_type != "f")
        ws.column_dimensions[get_column_letter(i)].width = min(max(width + 2, 11), 45)
    ws.freeze_panes = "A2"
    return ws


async def export(req: web.Request):
    from .app import CHARGE, METHOD
    from .pages import month_arg
    fid, month = req.app[FLEET], month_arg(req)
    a, b = month_bounds(month)
    async with Session() as s:
        sts = [await statement(s, i, month) for i in await list_investors(s, fid)]

        async def rows(model, *opts):
            return (await s.execute(select(model).where(
                model.fleet_id == fid, model.date >= a, model.date < b)
                .options(*opts).order_by(model.date, model.id))).scalars().all()
        pays = await rows(Payment, selectinload(Payment.car), selectinload(Payment.driver))
        exps = await rows(Expense, selectinload(Expense.car))
        payouts = (await s.execute(select(Payout).where(Payout.fleet_id == fid, Payout.month == month)
                                   .options(selectinload(Payout.investor))
                                   .order_by(Payout.paid_at, Payout.id))).scalars().all()
    wb = Workbook()
    wb.remove(wb.active)
    add_sheet(wb, "Авто", ["Інвестор", "Авто", "Номер", "Дохід, грн", "Витрати, грн", "Комісія, грн",
                           "До виплати, грн", "Дохід і виплата, $"],
              [[st.investor.name, ln.car.model, ln.car.plate, ln.income, ln.expenses, ln.fee, ln.net, ln.net_usd]
               for st in sts for ln in st.lines], (4, 5, 6, 7, 8))
    add_sheet(wb, "Інвестори", ["Інвестор", "Авто", "До виплати, грн", "Виплачено, грн", "Залишок, грн",
                                "До виплати, $", "Виплачено, $", "Залишок, $"],
              [[st.investor.name, len(st.lines), st.payable, st.paid, st.remaining, st.payable_usd, st.paid_usd,
                st.remaining_usd] for st in sts if not st.investor.is_own], (3, 4, 5, 6, 7, 8))
    add_sheet(wb, "Оплати", ["Дата", "Авто", "Номер", "Водій", "Сума, грн", "Сума, $", "Спосіб", "Примітка"],
              [[p.date, p.car.model, p.car.plate, p.driver.name if p.driver else None,
                p.amount if p.currency == "UAH" else None, p.amount if p.currency == "USD" else None,
                METHOD.get(p.method, p.method), p.note] for p in pays], (5, 6))
    add_sheet(wb, "Витрати", ["Дата", "Авто", "Номер", "Категорія", "Опис", "Сума, грн", "Хто платить"],
              [[x.date, x.car.model, x.car.plate, EXPENSE_CATEGORIES.get(x.category, x.category), x.description,
                x.amount, CHARGE.get(x.charge_to, x.charge_to)] for x in exps], (6,))
    add_sheet(wb, "Виплати", ["Дата", "Інвестор", "Сума, грн", "Сума, $"],
              [[p.paid_at, p.investor.name, p.amount if p.currency == "UAH" else None,
                p.amount if p.currency == "USD" else None] for p in payouts], (3, 4))
    wb.properties.title = f"Автопарк, {month_title(month)}"
    buf = io.BytesIO()
    wb.save(buf)
    return web.Response(
        body=buf.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="avtopark-{month}.xlsx"'})
