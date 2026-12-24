"""Import the "Авто" tab of Andriy's Google Sheet (exported as CSV or XLSX).

Sheet layout: one column per car (B, C, ...). Rows 1-11 are car details,
then each row is "date | amount received for car B | for car C | ...".
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import re
import statistics
from collections import Counter
from dataclasses import dataclass, field

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import (
    Car, CarIssue, CarStatus, Driver, Expense, Investor, PayMethod, Payment, PaymentClaim, Payout,
    Rental, RentPeriod, User,
)
from .util import normalize_plate

DATE_RE = re.compile(r"^\s*(\d{1,2})\.(\d{1,2})\.(\d{4})\s*$")
OWN_INVESTOR_NAMES = {"ужва"}  # Andriy's own cars: no management fee
MONTHLY_THRESHOLD = 15000      # payments this big are treated as monthly rent


@dataclass
class ImportReport:
    cars: int = 0
    investors: int = 0
    drivers: int = 0
    payments: int = 0
    total: int = 0
    per_car: dict[str, int] = field(default_factory=dict)
    fixed_dates: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def text(self) -> str:
        lines = [
            "✅ Імпорт завершено",
            f"Авто: {self.cars}, інвесторів: {self.investors}, водіїв: {self.drivers}",
            f"Оплат: {self.payments} на суму {self.total:,} грн".replace(",", " "),
        ]
        if self.fixed_dates:
            lines.append("\n🛠 Виправлені дати (схожі на описку):")
            lines += [f"• {x}" for x in self.fixed_dates]
        if self.warnings:
            lines.append("\n⚠️ Звернути увагу:")
            lines += [f"• {x}" for x in self.warnings]
        return "\n".join(lines)


def read_rows(data: bytes, filename: str) -> list[list[str]]:
    if filename.lower().endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook

        wb = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
        ws = wb["Авто"] if "Авто" in wb.sheetnames else wb.worksheets[0]
        rows = []
        for r in ws.iter_rows(values_only=True):
            rows.append([_cell_str(v) for v in r])
        return rows
    text = data.decode("utf-8-sig", errors="replace")
    return [list(r) for r in csv.reader(io.StringIO(text))]


def _cell_str(v) -> str:
    if v is None:
        return ""
    if isinstance(v, dt.datetime):
        return v.strftime("%d.%m.%Y")
    if isinstance(v, dt.date):
        return v.strftime("%d.%m.%Y")
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def parse_money(s: str) -> int | None:
    digits = re.sub(r"[^\d]", "", s or "")
    if not digits:
        return None
    val = int(digits)
    return -val if (s or "").strip().startswith("-") else val


def parse_date(s: str) -> dt.date | None:
    m = DATE_RE.match(s or "")
    if not m:
        return None
    d, mo, y = map(int, m.groups())
    try:
        return dt.date(y, mo, d)
    except ValueError:
        return None


def _fix_dates(dates: list[dt.date | None], report: ImportReport) -> list[dt.date | None]:
    """Sheet rows go in date order. A date far outside its neighbours is a typo:
    try the neighbours' year/month with the same day."""
    out = list(dates)
    idx = [i for i, d in enumerate(out) if d]
    for k, i in enumerate(idx):
        d = out[i]
        prev = out[idx[k - 1]] if k > 0 else None
        nxt = out[idx[k + 1]] if k + 1 < len(idx) else None
        if not prev or not nxt or prev <= d <= nxt:
            continue
        if prev > nxt:  # neighbours themselves out of order, skip
            continue
        cands = []
        for y in {prev.year, nxt.year}:
            for m in {prev.month, nxt.month, d.month}:
                try:
                    c = dt.date(y, m, d.day)
                except ValueError:
                    continue
                if prev <= c <= nxt:
                    cands.append(c)
        if cands:
            fixed = min(cands, key=lambda c: abs((c - prev).days))
            report.fixed_dates.append(f"{d:%d.%m.%Y} → {fixed:%d.%m.%Y}")
            out[i] = fixed
    return out


def _cell(rows, r, c) -> str:
    try:
        return (rows[r][c] or "").strip()
    except IndexError:
        return ""


def _find_row(rows, label: str, default: int) -> int:
    for i, row in enumerate(rows[:15]):
        if row and row[0].strip().lower().startswith(label.lower()):
            return i
    return default


async def _detach_users(s: AsyncSession, fleet_id: int) -> list[tuple[User, str | None, str | None]]:
    """Investor and driver rows are about to be replaced: unlink Telegram users, remember names."""
    links = []
    for u in (await s.execute(select(User).where(User.fleet_id == fleet_id))).scalars().all():
        inv = await s.get(Investor, u.investor_id) if u.investor_id else None
        drv = await s.get(Driver, u.driver_id) if u.driver_id else None
        if inv or drv:
            links.append((u, inv.name.lower() if inv else None, drv.name.lower() if drv else None))
            u.investor_id = u.driver_id = None
    await s.flush()
    return links


async def import_sheet(s: AsyncSession, fleet_id: int, rows: list[list[str]],
                       replace: bool = False) -> ImportReport:
    report = ImportReport()
    existing = (await s.execute(select(func.count(Car.id)).where(Car.fleet_id == fleet_id))).scalar()
    if existing and not replace:
        raise ValueError("У базі вже є авто. Імпорт можливий лише в порожню базу.")
    links = []
    if existing and replace:
        links = await _detach_users(s, fleet_id)
        for model in (PaymentClaim, CarIssue, Payment, Expense, Rental, Payout, Car, Driver, Investor):
            await s.execute(delete(model).where(model.fleet_id == fleet_id))
        await s.flush()

    r_ins = _find_row(rows, "Страховка", 0)
    r_year = _find_row(rows, "Год", 1)
    r_model = _find_row(rows, "Марка", 2)
    r_owner = _find_row(rows, "Хозяин", 3)
    r_vin = _find_row(rows, "VIN", 4)
    r_plate = _find_row(rows, "Номер", 5)
    r_usd = _find_row(rows, "Стоимость", 6)
    r_uah = r_usd + 1
    r_drvphone = _find_row(rows, "тел", 9)
    r_driver = r_drvphone - 1
    r_tracker = _find_row(rows, "трекер", 10)

    ncols = max(len(rows[r_plate]), len(rows[r_model]))
    car_cols = [c for c in range(1, ncols) if _cell(rows, r_plate, c) or _cell(rows, r_model, c)]

    data_rows = [i for i in range(r_tracker + 1, len(rows)) if parse_date(_cell(rows, i, 0))]
    dates = _fix_dates([parse_date(_cell(rows, i, 0)) for i in data_rows], report)

    investors: dict[str, Investor] = {}
    drivers: dict[str, Driver] = {}
    vins = Counter(_cell(rows, r_vin, c) for c in car_cols if _cell(rows, r_vin, c))

    for c in car_cols:
        plate_raw = _cell(rows, r_plate, c)
        plate = normalize_plate(plate_raw)
        model = _cell(rows, r_model, c) or "?"
        year_raw = _cell(rows, r_year, c)
        ym = re.match(r"(\d{4})", year_raw)
        keys = re.search(r"\((.*?)\)", year_raw)

        owner = _cell(rows, r_owner, c)
        inv = None
        if owner:
            key = owner.lower()
            inv = investors.get(key)
            if inv is None:
                inv = Investor(fleet_id=fleet_id, name=owner, is_own=key in OWN_INVESTOR_NAMES)
                s.add(inv)
                investors[key] = inv

        vin = _cell(rows, r_vin, c) or None
        if vin and vins[vin] > 1:
            report.warnings.append(f"{plate}: VIN {vin} повторюється в кількох авто — перевірити")

        car = Car(
            fleet_id=fleet_id, investor=inv, plate=plate, model=model,
            year=int(ym.group(1)) if ym else None,
            keys_note=keys.group(1) if keys else None,
            vin=vin,
            purchase_usd=parse_money(_cell(rows, r_usd, c)),
            purchase_uah=parse_money(_cell(rows, r_uah, c)),
            insurance_until=parse_date(_cell(rows, r_ins, c)),
            tracker_phone=_cell(rows, r_tracker, c) or None,
            status=CarStatus.IDLE,
        )
        s.add(car)
        await s.flush()
        report.cars += 1
        if car.insurance_until is None:
            report.warnings.append(f"{plate} {model}: не вказана дата страховки")

        amounts: list[tuple[dt.date, int]] = []
        for i, d in zip(data_rows, dates):
            amt = parse_money(_cell(rows, i, c))
            if amt and amt > 0 and d:
                amounts.append((d, amt))
                s.add(Payment(fleet_id=fleet_id, car_id=car.id, date=d, amount=amt,
                              method=PayMethod.UNKNOWN, source="import"))
        car_total = sum(a for _, a in amounts)
        report.payments += len(amounts)
        report.total += car_total
        report.per_car[plate] = car_total

        dname = _cell(rows, r_driver, c)
        if dname:
            dkey = dname.lower()
            drv = drivers.get(dkey)
            if drv is None:
                drv = Driver(fleet_id=fleet_id, name=dname, phone=_cell(rows, r_drvphone, c) or None)
                s.add(drv)
                await s.flush()
                drivers[dkey] = drv
            recent = [a for _, a in sorted(amounts)[-8:]]
            monthly = bool(recent) and statistics.median(recent) >= MONTHLY_THRESHOLD
            if monthly:
                rent = sorted(amounts)[-1][1]
            elif recent:
                last4 = recent[-4:]
                best = max(Counter(last4).values())
                rent = next(a for a in reversed(last4) if last4.count(a) == best)
            else:
                rent = 0
            start = amounts[0][0] if amounts else dt.date.today()
            s.add(Rental(fleet_id=fleet_id, car_id=car.id, driver_id=drv.id, start_date=start,
                         rent_amount=rent,
                         period=RentPeriod.MONTH if monthly else RentPeriod.WEEK))
            car.status = CarStatus.ACTIVE
        else:
            report.warnings.append(f"{plate} {model}: немає водія — статус «простій»")

    phones = Counter(d.phone for d in drivers.values() if d.phone)
    for ph, n in phones.items():
        if n > 1:
            names = ", ".join(d.name for d in drivers.values() if d.phone == ph)
            report.warnings.append(f"Однаковий телефон {ph} у водіїв: {names}")

    report.investors = len(investors)
    report.drivers = len(drivers)
    await s.flush()
    for user, inv_name, drv_name in links:  # the same people keep their access after re-import
        if inv_name in investors:
            user.investor_id = investors[inv_name].id
        if drv_name in drivers:
            user.driver_id = drivers[drv_name].id
    await s.commit()
    return report
