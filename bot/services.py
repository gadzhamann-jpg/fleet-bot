"""Business logic: debts, car card numbers, investor statements, alerts.
Kept separate from Telegram code so the web panel / investor cabinet can reuse it."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from .models import (
    Car, CarIssue, CarStatus, ChargeTo, ClaimStatus, Currency, Driver, Expense, Fleet, Investor, IssueStatus,
    Payment, PaymentClaim, Payout, Rental, RentPeriod,
)
from .util import add_month, month_bounds, plate_key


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


# ---------- changes to a car (the bot and the web panel do the same thing) ----------

async def set_status(car: Car, status: str, today: dt.date):
    car.status = status
    if status in (CarStatus.IDLE, CarStatus.SOLD) and (r := current_rental(car)):
        r.end_date = today


async def change_rent(s: AsyncSession, car: Car, amount: int, currency: str, period: str, today: dt.date):
    """Same driver, new terms: a new rental row, so the old terms stay in history."""
    r = current_rental(car)
    if r.start_date >= today:  # terms set today are simply corrected
        r.rent_amount, r.currency, r.period = amount, currency, period
        return
    r.end_date = today - dt.timedelta(days=1)
    s.add(Rental(fleet_id=car.fleet_id, car_id=car.id, driver_id=r.driver_id, start_date=today,
                 rent_amount=amount, period=period, currency=currency, deposit=r.deposit))
    car.status = CarStatus.ACTIVE


async def assign_driver(s: AsyncSession, car: Car, name: str, phone: str | None, amount: int,
                        currency: str, period: str, today: dt.date, deposit: int | None = None) -> Driver:
    """Gives the car to a driver: an existing one with the same name, or a new one."""
    if r := current_rental(car):
        r.end_date = today
    # Compared in Python: SQLite cannot lower-case Cyrillic.
    drivers = (await s.execute(select(Driver).where(Driver.fleet_id == car.fleet_id))).scalars()
    drv = next((d for d in drivers if d.name.lower() == name.lower()), None)
    if drv is None:
        drv = Driver(fleet_id=car.fleet_id, name=name, phone=phone)
        s.add(drv)
        await s.flush()
    elif phone:
        drv.phone = phone
    drv.active = True
    s.add(Rental(fleet_id=car.fleet_id, car_id=car.id, driver_id=drv.id, start_date=today,
                 rent_amount=amount, period=period, currency=currency, deposit=deposit))
    car.status = CarStatus.ACTIVE
    return drv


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
    income_total: int        # UAH
    expense_total: int
    income_month: int        # UAH
    expense_month: int
    usd_total: int           # USD income
    usd_month: int
    last_payments: list[Payment]
    last_expenses: list[Expense]
    last_paid: dt.date | None


async def _income(s: AsyncSession, car_id: int, currency: str, a=None, b=None) -> int:
    q = select(func.coalesce(func.sum(Payment.amount), 0)).where(
        Payment.car_id == car_id, Payment.currency == currency)
    if a is not None:
        q = q.where(Payment.date >= a, Payment.date < b)
    return (await s.execute(q)).scalar()


async def car_stats(s: AsyncSession, car_id: int, month: str) -> CarStats:
    a, b = month_bounds(month)
    inc_t = await _income(s, car_id, Currency.UAH)
    exp_t = (await s.execute(select(func.coalesce(func.sum(Expense.amount), 0)).where(Expense.car_id == car_id))).scalar()
    inc_m = await _income(s, car_id, Currency.UAH, a, b)
    usd_t = await _income(s, car_id, Currency.USD)
    usd_m = await _income(s, car_id, Currency.USD, a, b)
    exp_m = (await s.execute(select(func.coalesce(func.sum(Expense.amount), 0)).where(
        Expense.car_id == car_id, Expense.date >= a, Expense.date < b))).scalar()
    lp = list((await s.execute(select(Payment).where(Payment.car_id == car_id)
                               .order_by(Payment.date.desc(), Payment.id.desc()).limit(5))).scalars())
    le = list((await s.execute(select(Expense).where(Expense.car_id == car_id)
                               .order_by(Expense.date.desc(), Expense.id.desc()).limit(5))).scalars())
    return CarStats(inc_t, exp_t, inc_m, exp_m, usd_t, usd_m, lp, le, lp[0].date if lp else None)


# ---------- investor statements ----------

@dataclass
class CarLine:
    car: Car
    income: int       # UAH
    expenses: int     # UAH
    fee: int          # UAH
    income_usd: int = 0

    @property
    def net(self) -> int:
        """UAH to pay out. Dollar rent is paid out in dollars separately (net_usd);
        repairs and fee are always taken from the hryvnia part."""
        return self.income - self.expenses - self.fee

    @property
    def net_usd(self) -> int:
        return self.income_usd


@dataclass
class Statement:
    investor: Investor
    month: str
    lines: list[CarLine] = field(default_factory=list)
    paid: int = 0
    paid_usd: int = 0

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
    @property
    def income_usd(self): return sum(x.income_usd for x in self.lines)
    @property
    def payable_usd(self): return sum(x.net_usd for x in self.lines)
    @property
    def remaining_usd(self): return self.payable_usd - self.paid_usd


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
        inc = await _income(s, car.id, Currency.UAH, a, b)
        usd = await _income(s, car.id, Currency.USD, a, b)
        exp = (await s.execute(select(func.coalesce(func.sum(Expense.amount), 0)).where(
            Expense.car_id == car.id, Expense.date >= a, Expense.date < b,
            Expense.charge_to == ChargeTo.INVESTOR))).scalar()
        if car.status == CarStatus.SOLD and not inc and not usd and not exp:
            continue
        # Assumption (to confirm with Andriy): the management fee is charged only
        # for months when the car earned money, so idle cars don't go negative.
        st.lines.append(CarLine(car, inc, exp, fee if (inc > 0 or usd > 0) else 0, usd))
    for cur in (Currency.UAH, Currency.USD):
        paid = (await s.execute(select(func.coalesce(func.sum(Payout.amount), 0)).where(
            Payout.investor_id == inv.id, Payout.month == month, Payout.currency == cur))).scalar()
        if cur == Currency.UAH:
            st.paid = paid
        else:
            st.paid_usd = paid
    return st


async def record_payout(s: AsyncSession, inv: Investor, month: str, amount: int, currency: str,
                        paid_at: dt.date, uid: int) -> Payout:
    """Remembers the numbers of the statement at the moment of the payout."""
    st = await statement(s, inv, month)
    if currency == Currency.USD:
        snap = dict(income=st.income_usd, expenses=0, fee=0)
    else:
        snap = dict(income=st.income, expenses=st.expenses, fee=st.fee)
    p = Payout(fleet_id=inv.fleet_id, investor_id=inv.id, month=month, amount=amount,
               currency=currency, paid_at=paid_at, created_by=uid, **snap)
    s.add(p)
    return p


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


# ---------- investor cabinet ----------

@dataclass
class Lifetime:
    car: Car
    income: int          # UAH
    income_usd: int
    expenses: int        # charged to investor, UAH
    fees: int            # management fee over all months with income, UAH
    usd_rate: float
    avg_month_net: int   # average of the last 3 full months, UAH equivalent

    @property
    def returned(self) -> int:
        """What the car has earned for its owner so far, in UAH (dollars at usd_rate)."""
        return self.income + round(self.income_usd * self.usd_rate) - self.expenses - self.fees

    @property
    def payback_pct(self) -> int | None:
        return round(self.returned / self.car.purchase_uah * 100) if self.car.purchase_uah else None

    @property
    def months_left(self) -> int | None:
        if not self.car.purchase_uah or self.avg_month_net <= 0:
            return None
        left = self.car.purchase_uah - self.returned
        return 0 if left <= 0 else -(-left // self.avg_month_net)


async def car_lifetime(s: AsyncSession, car: Car, fee: int, usd_rate: float, today: dt.date) -> Lifetime:
    pays = list((await s.execute(select(Payment.date, Payment.amount, Payment.currency)
                                 .where(Payment.car_id == car.id))).all())
    exps = list((await s.execute(select(Expense.date, Expense.amount).where(
        Expense.car_id == car.id, Expense.charge_to == ChargeTo.INVESTOR))).all())
    by_month: dict[str, int] = {}
    inc = usd = 0
    for d, a, cur in pays:
        uah = round(a * usd_rate) if cur == Currency.USD else a
        by_month[d.strftime("%Y-%m")] = by_month.get(d.strftime("%Y-%m"), 0) + uah
        if cur == Currency.USD:
            usd += a
        else:
            inc += a
    exp = sum(a for _, a in exps)
    exp_by_month: dict[str, int] = {}
    for d, a in exps:
        exp_by_month[d.strftime("%Y-%m")] = exp_by_month.get(d.strftime("%Y-%m"), 0) + a
    fees = fee * sum(1 for v in by_month.values() if v > 0)
    cur_m = today.strftime("%Y-%m")
    last3 = []
    m = cur_m
    for _ in range(3):
        y, mo = map(int, m.split("-"))
        m = f"{y - (mo == 1)}-{(mo - 2) % 12 + 1:02d}"
        got = by_month.get(m, 0)
        last3.append(got - exp_by_month.get(m, 0) - (fee if got > 0 else 0))
    avg = round(sum(last3) / 3)
    return Lifetime(car, inc, usd, exp, fees, usd_rate, avg)


async def investor_cars(s: AsyncSession, investor_id: int) -> list[Car]:
    q = (select(Car).where(Car.investor_id == investor_id, Car.status != CarStatus.SOLD)
         .options(selectinload(Car.investor), selectinload(Car.rentals).selectinload(Rental.driver))
         .order_by(Car.plate))
    return list((await s.execute(q)).scalars())


async def investor_expenses(s: AsyncSession, investor_id: int, month: str) -> list[Expense]:
    a, b = month_bounds(month)
    q = (select(Expense).join(Car, Car.id == Expense.car_id)
         .where(Car.investor_id == investor_id, Expense.charge_to == ChargeTo.INVESTOR,
                Expense.date >= a, Expense.date < b)
         .options(selectinload(Expense.car)).order_by(Expense.date, Expense.id))
    return list((await s.execute(q)).scalars())


async def investor_payouts(s: AsyncSession, investor_id: int, limit: int = 24) -> list[Payout]:
    q = (select(Payout).where(Payout.investor_id == investor_id)
         .order_by(Payout.paid_at.desc(), Payout.id.desc()).limit(limit))
    return list((await s.execute(q)).scalars())


async def usd_rate(s: AsyncSession, fleet_id: int) -> float:
    fleet = await s.get(Fleet, fleet_id)
    return (fleet.usd_rate if fleet else None) or 45.0


# ---------- driver bot ----------

@dataclass
class RentStatus:
    """Where a driver stands with the rent of one car. Same rule as debtors():
    the next payment is due one period after the last recorded one, whatever its amount."""
    car: Car
    rental: Rental
    last: Payment | None
    due: dt.date | None      # first unpaid payment date; None while the car is in repair
    overdue_days: int        # negative: days left until the payment
    owed: int                # rent for all payment dates up to today, in rental currency


async def driver_rentals(s: AsyncSession, driver_id: int) -> list[Rental]:
    q = (select(Rental).join(Car, Car.id == Rental.car_id)
         .where(Rental.driver_id == driver_id, Rental.end_date.is_(None), Car.status != CarStatus.SOLD)
         .options(selectinload(Rental.car), selectinload(Rental.driver)).order_by(Car.plate))
    return list((await s.execute(q)).scalars())


async def rent_status(s: AsyncSession, r: Rental, today: dt.date) -> RentStatus:
    # A changed rent starts a new Rental row, so look from this driver's first rental of the car.
    # Payments imported from the sheet have no driver.
    since = (await s.execute(select(func.min(Rental.start_date)).where(
        Rental.car_id == r.car_id, Rental.driver_id == r.driver_id))).scalar()
    last = (await s.execute(select(Payment).where(
        Payment.car_id == r.car_id, Payment.date >= since,
        or_(Payment.driver_id == r.driver_id, Payment.driver_id.is_(None)))
        .order_by(Payment.date.desc(), Payment.id.desc()).limit(1))).scalars().first()
    if r.car.status != CarStatus.ACTIVE:
        return RentStatus(r.car, r, last, None, 0, 0)

    def due_date(n: int) -> dt.date:
        """n-th unpaid payment date, from 0."""
        base, n = (last.date, n + 1) if last else (r.start_date, n)
        return add_month(base, n) if r.period == RentPeriod.MONTH else base + dt.timedelta(days=7 * n)

    periods = 0
    while due_date(periods) <= today:
        periods += 1
    due = due_date(0)
    return RentStatus(r.car, r, last, due, (today - due).days, periods * r.rent_amount)


async def driver_payments(s: AsyncSession, driver_id: int, limit: int = 10) -> list[Payment]:
    """Only payments recorded for this driver: imported ones may belong to a previous driver."""
    q = (select(Payment).where(Payment.driver_id == driver_id).options(selectinload(Payment.car))
         .order_by(Payment.date.desc(), Payment.id.desc()).limit(limit))
    return list((await s.execute(q)).scalars())


async def pending_claims(s: AsyncSession, fleet_id: int, driver_id: int | None = None) -> list[PaymentClaim]:
    q = (select(PaymentClaim).where(PaymentClaim.fleet_id == fleet_id,
                                    PaymentClaim.status == ClaimStatus.PENDING)
         .options(selectinload(PaymentClaim.car), selectinload(PaymentClaim.driver)).order_by(PaymentClaim.id))
    if driver_id is not None:
        q = q.where(PaymentClaim.driver_id == driver_id)
    return list((await s.execute(q)).scalars())


async def open_issues(s: AsyncSession, fleet_id: int, driver_id: int | None = None) -> list[CarIssue]:
    q = (select(CarIssue).where(CarIssue.fleet_id == fleet_id, CarIssue.status != IssueStatus.DONE)
         .options(selectinload(CarIssue.car), selectinload(CarIssue.driver)).order_by(CarIssue.id))
    if driver_id is not None:
        q = q.where(CarIssue.driver_id == driver_id)
    return list((await s.execute(q)).scalars())
