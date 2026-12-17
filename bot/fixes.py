"""One-time data fixes, applied once per database (remembered in the meta table)."""
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Car, Currency, Fleet, Meta, Payment, RentPeriod
from .services import current_rental, get_car
from .util import plate_key

log = logging.getLogger(__name__)


async def _car_by_plate(s: AsyncSession, fleet_id: int, plate: str) -> Car | None:
    for car in (await s.execute(select(Car).where(Car.fleet_id == fleet_id))).scalars():
        if plate_key(car.plate) == plate_key(plate):
            return await get_car(s, car.id)
    return None


async def fix_rent_terms_2026_12_17(s: AsyncSession, fleet_id: int):
    """Mykola, 17.12.2026: Lexus and Mazda pay once a month in US dollars;
    Tesla Y pays 4200 UAH every week. Old payments stay as they were recorded (UAH)."""
    fleet = await s.get(Fleet, fleet_id)
    rate = fleet.usd_rate or 45.0
    for plate in ("KA 3830 EC", "KA 1421 MH"):  # Lexus, Mazda
        car = await _car_by_plate(s, fleet_id, plate)
        r = current_rental(car) if car else None
        if r and r.currency == Currency.UAH:
            last = (await s.execute(select(Payment.amount).where(Payment.car_id == car.id)
                                    .order_by(Payment.date.desc()).limit(1))).scalar()
            r.currency = Currency.USD
            r.period = RentPeriod.MONTH
            r.rent_amount = int(round((last or r.rent_amount) / rate / 10) * 10)
            log.info("%s: rent set to $%s/month", plate, r.rent_amount)
    car = await _car_by_plate(s, fleet_id, "AA 4200 YD")  # Tesla Y
    r = current_rental(car) if car else None
    if r:
        r.period = RentPeriod.WEEK
        r.rent_amount = 4200
        r.currency = Currency.UAH


FIXES = [("rent_terms_2026_12_17", fix_rent_terms_2026_12_17)]


async def apply_fixes(session_factory, fleet_id: int):
    async with session_factory() as s:
        for key, fn in FIXES:
            if await s.get(Meta, key):
                continue
            await fn(s, fleet_id)
            s.add(Meta(key=key, value="done"))
            await s.commit()
            log.info("Applied data fix %s", key)
