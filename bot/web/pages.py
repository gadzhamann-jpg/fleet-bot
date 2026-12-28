"""Pages (GET). All numbers come from services.py, the same as in the bot."""
from __future__ import annotations

import datetime as dt
import io
import re

from aiohttp import web
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from .. import config
from ..db import Session
from ..handlers.common import today
from ..models import (
    Car, CarIssue, CarStatus, Currency, Driver, Expense, Fleet, Investor, Payment, PaymentClaim, Payout,
    Rental, Role, User,
)
from ..services import (
    car_lifetime, car_stats, current_rental, debtors, fee_for, insurance_alerts, investor_expenses,
    list_cars, list_investors, open_issues, pending_claims, rent_status, statement,
)
from ..util import month_bounds, shift_month
from .app import render
from .keys import BOT, FLEET

routes = web.RouteTableDef()
SHORT = ["", "січ", "лют", "бер", "кві", "тра", "чер", "лип", "сер", "вер", "жов", "лис", "гру"]


def month_arg(req: web.Request) -> str:
    m = req.query.get("month", "")
    if re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", m):
        return m
    return today().strftime("%Y-%m")


def int_arg(req: web.Request, name: str) -> int | None:
    v = req.query.get(name, "")
    return int(v) if v.isascii() and v.isdigit() and len(v) < 10 else None


def months(month: str) -> dict:
    return dict(month=month, prev=shift_month(month, -1), next=shift_month(month, 1),
                is_now=month == today().strftime("%Y-%m"))


async def owned(s, model, obj_id, fleet_id: int, *options):
    """A row of this fleet, or 404."""
    x = None
    if str(obj_id).isdigit() and int(obj_id) < 2 ** 31:
        x = (await s.execute(select(model).where(model.id == int(obj_id), model.fleet_id == fleet_id)
                             .options(*options))).scalars().first()
    if x is None:
        raise web.HTTPNotFound()
    return x


CAR_FULL = (selectinload(Car.investor), selectinload(Car.rentals).selectinload(Rental.driver))


async def all_cars(s, fleet_id: int) -> list[Car]:
    """Including sold ones (services.list_cars hides them)."""
    return list((await s.execute(select(Car).where(Car.fleet_id == fleet_id).options(*CAR_FULL)
                                 .order_by(Car.status == CarStatus.SOLD, Car.model, Car.plate))).scalars())


async def car_rows(s, fleet: Fleet, cars: list[Car], levels: dict) -> list[dict]:
    fees = {}
    rows = []
    for car in cars:
        fee = 0
        if car.investor:
            if car.investor_id not in fees:
                fees[car.investor_id] = await fee_for(s, car.investor)
            fee = fees[car.investor_id]
        life = await car_lifetime(s, car, fee, fleet.usd_rate or 45.0, today())
        rows.append(dict(car=car, rental=current_rental(car), debt=levels.get(car.id), pct=life.payback_pct,
                         left=(car.insurance_until - today()).days if car.insurance_until else None))
    return rows


async def income_by_month(s, fleet_id: int, last: str, rate: float) -> list[dict]:
    """12 months ending with `last`, dollars converted at the fleet rate."""
    first = shift_month(last, -11)
    a, b = month_bounds(first)[0], month_bounds(last)[1]
    sums = {shift_month(first, i): 0 for i in range(12)}
    for d, amount, cur in (await s.execute(
            select(Payment.date, func.sum(Payment.amount), Payment.currency)
            .where(Payment.fleet_id == fleet_id, Payment.date >= a, Payment.date < b)
            .group_by(Payment.date, Payment.currency))).all():
        sums[d.strftime("%Y-%m")] += round(amount * rate) if cur == Currency.USD else amount
    top = max(sums.values()) or 1
    return [dict(month=m, name=SHORT[int(m[5:])], value=v, height=round(v / top * 100, 1),
                 label=f"{v / 1000:.0f}" if v else "") for m, v in sums.items()]


async def claim_rows(s, fleet_id: int) -> list[dict]:
    """Payments reported by drivers, each with a payment that may be the same money."""
    out = []
    for cl in await pending_claims(s, fleet_id):
        same = (await s.execute(select(Payment).where(
            Payment.car_id == cl.car_id, Payment.date >= cl.date - dt.timedelta(days=3))
            .order_by(Payment.date.desc(), Payment.id.desc()).limit(1))).scalars().first()
        out.append(dict(claim=cl, same=same))
    return out


@routes.get("/")
async def overview(req: web.Request):
    fid, month = req.app[FLEET], month_arg(req)
    async with Session() as s:
        fleet = await s.get(Fleet, fid)
        rate = fleet.usd_rate or 45.0
        debts = await debtors(s, fid, today())
        rows = await car_rows(s, fleet, await list_cars(s, fid), {d.car.id: d for d in debts})
        sts = [await statement(s, i, month) for i in await list_investors(s, fid)]
        a, b = month_bounds(month)
        income = dict((await s.execute(select(Payment.currency, func.sum(Payment.amount)).where(
            Payment.fleet_id == fid, Payment.date >= a, Payment.date < b).group_by(Payment.currency))).all())
        spent = (await s.execute(select(func.coalesce(func.sum(Expense.amount), 0)).where(
            Expense.fleet_id == fid, Expense.date >= a, Expense.date < b))).scalar()
        chart = await income_by_month(s, fid, today().strftime("%Y-%m"), rate)
        ins = await insurance_alerts(s, fid, today(), config.INSURANCE_WARN_DAYS)
        claims, issues = await claim_rows(s, fid), await open_issues(s, fid)
    red = [d for d in debts if d.level == "red"]
    overdue = {c: sum(d.rental.rent_amount for d in red if d.rental.currency == c) for c in ("UAH", "USD")}
    return render(req, "overview.html", **months(month), today=today(), rate=rate, rows=rows, debts=debts,
                  red=red, overdue=overdue, income=income, spent=spent, fee=sum(x.fee for x in sts),
                  sts=[x for x in sts if x.lines], chart=chart, ins=ins, claims=claims, issues=issues)


@routes.get("/cars")
async def cars(req: web.Request):
    fid = req.app[FLEET]
    show_sold = req.query.get("sold") == "1"
    async with Session() as s:
        fleet = await s.get(Fleet, fid)
        every = await all_cars(s, fid)
        sold = sum(1 for c in every if c.status == CarStatus.SOLD)
        shown = [c for c in every if show_sold or c.status != CarStatus.SOLD]
        rows = await car_rows(s, fleet, shown, {d.car.id: d for d in await debtors(s, fid, today())})
        investors = await list_investors(s, fid)
    return render(req, "cars.html", rows=rows, sold=sold, show_sold=show_sold, investors=investors)


@routes.get("/cars/{id}")
async def car(req: web.Request):
    fid = req.app[FLEET]
    async with Session() as s:
        fleet = await s.get(Fleet, fid)
        c = await owned(s, Car, req.match_info["id"], fid, *CAR_FULL)
        st = await car_stats(s, c.id, today().strftime("%Y-%m"))
        life = await car_lifetime(s, c, await fee_for(s, c.investor) if c.investor else 0,
                                  fleet.usd_rate or 45.0, today())
        debt = next((d for d in await debtors(s, fid, today()) if d.car.id == c.id), None)
        pays = list((await s.execute(select(Payment).where(Payment.car_id == c.id)
                                     .options(selectinload(Payment.driver))
                                     .order_by(Payment.date.desc(), Payment.id.desc()).limit(15))).scalars())
        exps = list((await s.execute(select(Expense).where(Expense.car_id == c.id)
                                     .order_by(Expense.date.desc(), Expense.id.desc()).limit(15))).scalars())
        investors = await list_investors(s, fid)
        drivers = await fleet_drivers(s, fid)
    return render(req, "car.html", car=c, rental=current_rental(c), st=st, life=life, debt=debt, pays=pays,
                  exps=exps, investors=investors, drivers=drivers,
                  left=(c.insurance_until - today()).days if c.insurance_until else None)


async def fleet_drivers(s, fleet_id: int) -> list[Driver]:
    return list((await s.execute(select(Driver).where(Driver.fleet_id == fleet_id)
                                 .order_by(Driver.name))).scalars())


async def ledger(req: web.Request, model, template: str, extra=None):
    """Payments and expenses: one month, optionally one car, with a form on top."""
    fid, month, car_id, edit_id = req.app[FLEET], month_arg(req), int_arg(req, "car"), int_arg(req, "edit")
    a, b = month_bounds(month)
    async with Session() as s:
        q = select(model).where(model.fleet_id == fid, model.date >= a, model.date < b)
        if car_id:
            q = q.where(model.car_id == car_id)
        opts = [selectinload(model.car).selectinload(Car.investor)]
        if model is Payment:
            opts.append(selectinload(Payment.driver))
        items = list((await s.execute(q.options(*opts).order_by(model.date.desc(), model.id.desc()))).scalars())
        edit = await owned(s, model, edit_id, fid) if edit_id else None
        every = await all_cars(s, fid)
        ctx = await extra(s, fid) if extra else {}
    totals = {c: sum(x.amount for x in items if getattr(x, "currency", "UAH") == c) for c in ("UAH", "USD")}
    return render(req, template, **months(month), items=items, totals=totals, edit=edit, cars=every,
                  car_id=car_id, new_car=int_arg(req, "new"), today=today(), **ctx)


@routes.get("/payments")
async def payments(req: web.Request):
    async def extra(s, fid):
        return dict(claims=await claim_rows(s, fid))
    return await ledger(req, Payment, "payments.html", extra)


@routes.get("/expenses")
async def expenses(req: web.Request):
    return await ledger(req, Expense, "expenses.html")


@routes.get("/investors")
async def investors(req: web.Request):
    fid, month = req.app[FLEET], month_arg(req)
    async with Session() as s:
        fleet = await s.get(Fleet, fid)
        sts = [await statement(s, i, month) for i in await list_investors(s, fid)]
    others = [x for x in sts if not x.investor.is_own]
    total = {k: sum(getattr(x, k) for x in others) for k in
             ("payable", "payable_usd", "paid", "paid_usd", "remaining", "remaining_usd", "fee")}
    return render(req, "investors.html", **months(month), sts=sts, total=total, default_fee=fleet.default_fee_per_car)


@routes.get("/investors/{id}")
async def investor(req: web.Request):
    fid, month = req.app[FLEET], month_arg(req)
    async with Session() as s:
        inv = await owned(s, Investor, req.match_info["id"], fid)
        fleet = await s.get(Fleet, fid)
        st = await statement(s, inv, month)
        exps = await investor_expenses(s, inv.id, month)
        payouts = list((await s.execute(select(Payout).where(Payout.investor_id == inv.id)
                                        .order_by(Payout.paid_at.desc(), Payout.id.desc()).limit(24))).scalars())
        linked = await linked_names(s, fid, Role.INVESTOR, User.investor_id)
    return render(req, "investor.html", **months(month), st=st, inv=inv, exps=exps, payouts=payouts,
                  today=today(), default_fee=fleet.default_fee_per_car, linked=linked.get(inv.id))


async def linked_names(s, fleet_id: int, role: str, column) -> dict[int, str]:
    """Who is connected to the bot: investor or driver id -> Telegram names."""
    out: dict[int, str] = {}
    for u in (await s.execute(select(User).where(
            User.fleet_id == fleet_id, User.role == role, User.active.is_(True), column.is_not(None)))).scalars():
        key = getattr(u, column.key)
        name = u.name or str(u.tg_id)
        out[key] = f"{out[key]}, {name}" if key in out else name
    return out


@routes.get("/drivers")
async def drivers(req: web.Request):
    fid = req.app[FLEET]
    async with Session() as s:
        open_now = (await s.execute(
            select(Rental).join(Car, Car.id == Rental.car_id)
            .where(Rental.fleet_id == fid, Rental.end_date.is_(None), Car.status != CarStatus.SOLD)
            .options(selectinload(Rental.car), selectinload(Rental.driver)).order_by(Rental.id))).scalars()
        rentals = list({r.car_id: r for r in open_now}.values())  # one per car, the latest
        rows = [dict(driver=r.driver, st=await rent_status(s, r, today())) for r in rentals]
        busy = {r.driver_id for r in rentals}
        former = [d for d in await fleet_drivers(s, fid) if d.id not in busy]
        linked = await linked_names(s, fid, Role.DRIVER, User.driver_id)
    rows.sort(key=lambda x: (-max(x["st"].overdue_days, 0), x["driver"].name))
    return render(req, "drivers.html", rows=rows, former=former, linked=linked)


@routes.get("/drivers/{id}")
async def driver(req: web.Request):
    fid = req.app[FLEET]
    async with Session() as s:
        d = await owned(s, Driver, req.match_info["id"], fid)
        rentals = list((await s.execute(select(Rental).where(Rental.driver_id == d.id)
                                        .options(selectinload(Rental.car))
                                        .order_by(Rental.start_date.desc(), Rental.id.desc()))).scalars())
        pays = list((await s.execute(select(Payment).where(Payment.driver_id == d.id)
                                     .options(selectinload(Payment.car))
                                     .order_by(Payment.date.desc(), Payment.id.desc()).limit(50))).scalars())
        linked = await linked_names(s, fid, Role.DRIVER, User.driver_id)
    return render(req, "driver.html", driver=d, rentals=rentals, pays=pays, linked=linked.get(d.id))


# ---- receipts: files stay in Telegram, the site only passes them on ----

SAFE_TYPES = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp",
              "pdf": "application/pdf"}


async def telegram_file(req: web.Request, ref: str):
    file_id = ref.split(":", 1)[1] if ref[:2] in ("p:", "d:") else ref
    buf = io.BytesIO()
    try:
        f = await req.app[BOT].get_file(file_id)
        await req.app[BOT].download_file(f.file_path, buf)
    except Exception:
        raise web.HTTPNotFound()
    ext = (f.file_path or "").rsplit(".", 1)[-1].lower()
    known = ext in SAFE_TYPES
    return web.Response(body=buf.getvalue(), content_type=SAFE_TYPES.get(ext, "application/octet-stream"),
                        headers={"Content-Disposition": "inline" if known else 'attachment; filename="receipt"'})


@routes.get("/receipt/{kind:expense|claim}/{id}")
async def receipt(req: web.Request):
    model, field = {"expense": (Expense, "photo_file_id"), "claim": (PaymentClaim, "receipt")}[req.match_info["kind"]]
    async with Session() as s:
        ref = getattr(await owned(s, model, req.match_info["id"], req.app[FLEET]), field)
    if not ref:
        raise web.HTTPNotFound()
    return await telegram_file(req, ref)


@routes.get(r"/receipt/issue/{id}/{n:\d{1,2}}")
async def issue_photo(req: web.Request):
    async with Session() as s:
        x = await owned(s, CarIssue, req.match_info["id"], req.app[FLEET])
    refs, n = (x.photos or "").split(), int(req.match_info["n"])
    if n >= len(refs):
        raise web.HTTPNotFound()
    return await telegram_file(req, refs[n])
