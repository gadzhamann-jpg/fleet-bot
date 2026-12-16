"""Business logic: debts, car card numbers, investor statements, alerts.
Kept separate from Telegram code so the web panel / investor cabinet can reuse it."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from .models import (
    Car, CarStatus, ChargeTo, Expense, Fleet, Investor, Payment, Payout, Rental, RentPeriod,
)
from .util import month_bounds, plate_key


# ---------- cars ----------

async def list_cars(s: AsyncSession, fleet_id: int, only_active=False) -> list[Car]:
    q = (select(Car).where(Car.fleet_id == fleet_id, Car.status != CarStatus.SOLD)
         .options(selectinload(Car.investor), selectinload(Car.rentals).selectinload(Rental.driver))
         .order_by(Car.plate))
    if only_active:
        q = q.where(Car.status == CarStatus.ACTIVE)
    return list((await s.execute(q)).scalars())


async def get_car(s: AsyncSession, car_id: int) -> Car | None:
    q = (select(Car).where(Car.id == car_id)
         .options(selectinload(Car.investor), selectinload(Car.rentals).selectinload(Rental.driver)))
    return (await s.execute(q)).scalars().first()


async def find_cars(s: AsyncSession, fleet_id: int, text: str) -> list[Car]:
    """Find by plate fragment ('4600'), model or driver name."""
    t = text.strip().lower()
    key = plate_key(text)
    out = []
    for car in await list_cars(s, fleet_id):
        r = current_rental(car)
        hay = [car.model.lower(), (r.driver.name.lower() if r else "")]
        if (key and key in plate_key(car.plate)) or any(t and t in h for h in hay):
            out.append(car)
    return out


def current_rental(car: Car) -> Rental | None:
    act = [r for r in car.rentals if r.end_date is None]
    return act[-1] if act else None


def car_label(car: Car) -> str:
    r = current_rental(car)
    drv = f" · {r.driver.name.split()[0]}" if r else ""
    return f"{car.plate} {car.model}{drv}"


async def last_payment_date(s: AsyncSession, car_id: int) -> dt.date | None:
    return (await s.execute(select(func.max(Payment.date)).where(Payment.car_id == car_id))).scalar()


# ---------- debts ----------

@dataclass
class DebtRow:
    car: Car
    rental: Rental
    last_paid: dt.date | None
    days: int
    level: str  # "red" (overdue) / "yellow" (due now, not paid yet)


def week_start(d: dt.date) -> dt.date:
    return d - dt.timedelta(days=d.weekday())


async def debtors(s: AsyncSession, fleet_id: int, today: dt.date) -> list[DebtRow]:
    """Weekly rent: 7-8 days since the last payment -> yellow (due now),
    9+ days -> red (overdue). Drivers pay on different weekdays, so we count
    from each car's own last payment. Monthly rent: yellow after 30 days, red after 33."""
    rows = []
    for car in await list_cars(s, fleet_id, only_active=True):
        r = current_rental(car)
        if not r:
            continue
        last = await last_payment_date(s, car.id)
        days = (today - last).days if last else 999
        level = None
        if r.period == RentPeriod.MONTH:
            if days > 33:
                level = "red"
            elif days > 30:
                level = "yellow"
        else:
            if days >= 9:
                level = "red"
            elif days >= 7:
                level = "yellow"
        if level:
            rows.append(DebtRow(car, r, last, days, level))
    rows.sort(key=lambda x: (x.level != "red", -x.days))
    return rows


# ---------- car stats ----------

@dataclass
class CarStats:
    income_total: int
    expense_total: int
    income_month: int
    expense_month: int
    last_payments: list[Payment]
    last_expenses: list[Expense]
    last_paid: dt.date | None


async def car_stats(s: AsyncSession, car_id: int, month: str) -> CarStats:
    a, b = month_bounds(month)
    inc_t = (await s.execute(select(func.coalesce(func.sum(Payment.amount), 0)).where(Payment.car_id == car_id))).scalar()
    exp_t = (await s.execute(select(func.coalesce(func.sum(Expense.amount), 0)).where(Expense.car_id == car_id))).scalar()
    inc_m = (await s.execute(select(func.coalesce(func.sum(Payment.amount), 0)).where(
        Payment.car_id == car_id, Payment.date >= a, Payment.date < b))).scalar()
    exp_m = (await s.execute(select(func.coalesce(func.sum(Expense.amount), 0)).where(
        Expense.car_id == car_id, Expense.date >= a, Expense.date < b))).scalar()
    lp = list((await s.execute(select(Payment).where(Payment.car_id == car_id)
                               .order_by(Payment.date.desc(), Payment.id.desc()).limit(5))).scalars())
    le = list((await s.execute(select(Expense).where(Expense.car_id == car_id)
                               .order_by(Expense.date.desc(), Expense.id.desc()).limit(5))).scalars())
    return CarStats(inc_t, exp_t, inc_m, exp_m, lp, le, lp[0].date if lp else None)


# ---------- investor statements ----------

@dataclass
class CarLine:
    car: Car
    income: int
    expenses: int
    fee: int

    @property
    def net(self) -> int:
        return self.income - self.expenses - self.fee


@dataclass
class Statement:
    investor: Investor
    month: str
    lines: list[CarLine] = field(default_factory=list)
    paid: int = 0

    @property
    def income(self): return sum(x.income for x in self.lines)
    @property
    def expenses(self): return sum(x.expenses for x in self.lines)
    @property
    def fee(self): return sum(x.fee for x in self.lines)
    @property
    def payable(self): return sum(x.net for x in self.lines)
    @property
    def remaining(self): return self.payable - self.paid


async def fee_for(s: AsyncSession, inv: Investor) -> int:
    if inv.is_own:
        return 0
    if inv.fee_per_car is not None:
        return inv.fee_per_car
    fleet = await s.get(Fleet, inv.fleet_id)
    return fleet.default_fee_per_car if fleet else 1000


async def statement(s: AsyncSession, inv: Investor, month: str) -> Statement:
    a, b = month_bounds(month)
    fee = await fee_for(s, inv)
    st = Statement(inv, month)
    cars = (await s.execute(select(Car).where(Car.investor_id == inv.id).order_by(Car.plate)
                            .options(selectinload(Car.rentals).selectinload(Rental.driver)))).scalars()
    for car in cars:
        inc = (await s.execute(select(func.coalesce(func.sum(Payment.amount), 0)).where(
            Payment.car_id == car.id, Payment.date >= a, Payment.date < b))).scalar()
        exp = (await s.execute(select(func.coalesce(func.sum(Expense.amount), 0)).where(
            Expense.car_id == car.id, Expense.date >= a, Expense.date < b,
            Expense.charge_to == ChargeTo.INVESTOR))).scalar()
        if car.status == CarStatus.SOLD and not inc and not exp:
            continue
        # Assumption (to confirm with Andriy): the management fee is charged only
        # for months when the car earned money, so idle cars don't go negative.
        st.lines.append(CarLine(car, inc, exp, fee if inc > 0 else 0))
    st.paid = (await s.execute(select(func.coalesce(func.sum(Payout.amount), 0)).where(
        Payout.investor_id == inv.id, Payout.month == month))).scalar()
    return st


async def list_investors(s: AsyncSession, fleet_id: int) -> list[Investor]:
    return list((await s.execute(select(Investor).where(Investor.fleet_id == fleet_id)
                                 .order_by(Investor.is_own.desc(), Investor.name))).scalars())


# ---------- alerts ----------

async def insurance_alerts(s: AsyncSession, fleet_id: int, today: dt.date, warn_days: int) -> list[tuple[Car, int]]:
    out = []
    for car in await list_cars(s, fleet_id):
        if car.insurance_until is None:
            continue
        left = (car.insurance_until - today).days
        if left <= warn_days:
            out.append((car, left))
    out.sort(key=lambda x: x[1])
    return out
