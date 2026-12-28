"""Forms (POST). The security middleware has already checked who is asking and the form's token."""
from __future__ import annotations

import datetime as dt
import re

from aiohttp import web
from sqlalchemy import select

from ..db import Session
from ..handlers.common import today
from ..handlers.driver_requests import (
    claim_payment_undone, close_issue, confirm_claim, duplicate_claim, reject_claim,
)
from ..models import (
    EXPENSE_CATEGORIES, Car, CarIssue, CarStatus, ChargeTo, Currency, Driver, Expense, Investor, Payment,
    PaymentClaim, PayMethod, Payout, RentPeriod,
)
from ..services import assign_driver, change_rent, current_rental, record_payout, set_status
from ..util import normalize_plate, plate_key
from .app import back
from .keys import BOT, FLASH, FLEET, USER
from .pages import CAR_FULL, owned

routes = web.RouteTableDef()


class Bad(Exception):
    """What the person has to correct."""


def action(path: str, default_back: str):
    """Runs the form handler, then returns to the page it was sent from with a message.
    The handler returns the message, or (message, address to open)."""
    def deco(fn):
        async def handler(req: web.Request):
            form = await req.post()
            url, kind = back(form, default_back), "ok"
            try:
                msg = await fn(req, form)
                if isinstance(msg, tuple):
                    msg, url = msg
            except Bad as ex:
                kind, msg = "bad", str(ex)
                url = back({"back": form.get("here", "")}, url)
            req.app[FLASH][req[USER].id] = (kind, msg)
            raise web.HTTPSeeOther(url)
        routes.post(path)(handler)
        return fn
    return deco


# ---- reading fields ----

def text(form, name: str, limit: int, required: str | None = None) -> str | None:
    v = " ".join(str(form.get(name, "")).replace("\x00", "").split())[:limit]
    if not v and required:
        raise Bad(required)
    return v or None


def number(form, name: str, limit: int, label: str, required=True) -> int | None:
    raw = str(form.get(name, "")).replace("\xa0", "").replace(" ", "")
    if not raw and not required:
        return None
    m = re.fullmatch(r"(\d{1,12})(?:[.,]0{1,2})?", raw, re.ASCII)
    if not m:
        raise Bad(f"{label}: напишіть ціле число, наприклад 6000.")
    n = int(m.group(1))
    if n > limit:
        raise Bad(f"{label}: завелике число. Перевірте, чи немає зайвих нулів.")
    if required and n == 0:
        raise Bad(f"{label}: має бути більше нуля.")
    return n


def date(form, name: str, label: str, required=True, future=False) -> dt.date | None:
    raw = str(form.get(name, ""))
    if not raw and not required:
        return None
    try:
        d = dt.date.fromisoformat(raw)
    except ValueError:
        raise Bad(f"{label}: вкажіть дату.")
    if not 2015 <= d.year <= 2045 or (d > today() and not future):
        raise Bad(f"{label}: перевірте дату, вона " + ("ще не настала." if d > today() and not future else "неправильна."))
    return d


def choice(form, name: str, allowed, label: str) -> str:
    v = str(form.get(name, ""))
    if v not in set(map(str, allowed)):
        raise Bad(f"{label}: оберіть зі списку.")
    return v


async def picked_car(s, req, form) -> Car:
    if not str(form.get("car", "")).isdigit():
        raise Bad("Оберіть авто.")
    return await owned(s, Car, form["car"], req.app[FLEET], *CAR_FULL)


def driver_on(car: Car, day: dt.date) -> int | None:
    """Who had the car on that day: payments are often written down later."""
    started = [r for r in car.rentals if r.start_date <= day]
    having = [r for r in started if r.end_date is None or r.end_date >= day]
    if having or started:
        return (having or started)[-1].driver_id
    r = current_rental(car)
    return r.driver_id if r else None


# ---- payments ----

@action("/payments/save", "/payments")
async def payment_save(req, form):
    async with Session() as s:
        car = await picked_car(s, req, form)
        d = date(form, "date", "Дата")
        fields = dict(amount=number(form, "amount", 1_000_000, "Сума"),
                      currency=choice(form, "currency", Currency, "Валюта"),
                      method=choice(form, "method", PayMethod, "Спосіб оплати"), note=text(form, "note", 500))
        if form.get("id"):
            p = await owned(s, Payment, form["id"], req.app[FLEET])
            if (p.car_id, p.date) != (car.id, d):
                p.driver_id = driver_on(car, d)
            p.car_id, p.date = car.id, d
            for k, v in fields.items():
                setattr(p, k, v)
            msg = "Оплату виправлено."
        else:
            s.add(Payment(fleet_id=req.app[FLEET], car_id=car.id, driver_id=driver_on(car, d), date=d,
                          source="web", created_by=req[USER].tg_id, **fields))
            msg = f"Оплату записано: {car.model}, {car.plate}."
        await s.commit()
    return msg


@action("/payments/{id}/delete", "/payments")
async def payment_delete(req, form):
    async with Session() as s:
        p = await owned(s, Payment, req.match_info["id"], req.app[FLEET])
        await s.delete(p)
        await s.commit()
    await claim_payment_undone(req.app[BOT], p.id)
    return "Оплату видалено."


@action("/claims/{id}/{what:ok|no|dup}", "/payments")
async def claim_decide(req, form):
    bot, uid, what = req.app[BOT], req[USER].tg_id, req.match_info["what"]
    async with Session() as s:
        cl = await owned(s, PaymentClaim, req.match_info["id"], req.app[FLEET])
        if what == "dup":
            p = await owned(s, Payment, form.get("payment", ""), req.app[FLEET])
            if p.car_id != cl.car_id:
                raise Bad("Ця оплата за інше авто.")
    if what == "ok":
        done, msg = await confirm_claim(bot, cl.id, uid), "Оплату зараховано, водія повідомлено."
    elif what == "no":
        done, msg = await reject_claim(bot, cl.id, uid), "Оплату відхилено, водія повідомлено."
    else:
        done, msg = await duplicate_claim(bot, cl.id, p.id, uid), "Готово, другого запису не буде."
    if not done:
        raise Bad("Цю оплату вже опрацьовано або водій її відкликав.")
    return msg


@action("/issues/{id}/done", "/")
async def issue_done(req, form):
    async with Session() as s:
        x = await owned(s, CarIssue, req.match_info["id"], req.app[FLEET])
    if not await close_issue(req.app[BOT], x.id):
        raise Bad("Цю проблему вже закрито.")
    return "Проблему закрито, водія повідомлено."


# ---- expenses ----

@action("/expenses/save", "/expenses")
async def expense_save(req, form):
    async with Session() as s:
        car = await picked_car(s, req, form)
        fields = dict(car_id=car.id, date=date(form, "date", "Дата"),
                      amount=number(form, "amount", 5_000_000, "Сума"),
                      category=choice(form, "category", EXPENSE_CATEGORIES, "Категорія"),
                      charge_to=choice(form, "charge_to", ChargeTo, "Хто платить"),
                      description=text(form, "description", 500))
        if form.get("id"):
            x = await owned(s, Expense, form["id"], req.app[FLEET])
            for k, v in fields.items():
                setattr(x, k, v)
            msg = "Витрату виправлено."
        else:
            s.add(Expense(fleet_id=req.app[FLEET], created_by=req[USER].tg_id, **fields))
            msg = f"Витрату записано: {car.model}, {car.plate}."
        await s.commit()
    return msg


@action("/expenses/{id}/delete", "/expenses")
async def expense_delete(req, form):
    async with Session() as s:
        await s.delete(await owned(s, Expense, req.match_info["id"], req.app[FLEET]))
        await s.commit()
    return "Витрату видалено."


# ---- cars ----

async def car_fields(s, req, form, car_id: int | None) -> dict:
    fid = req.app[FLEET]
    plate = normalize_plate(text(form, "plate", 20, "Вкажіть номер авто."))[:20]
    for other_id, other in (await s.execute(select(Car.id, Car.plate).where(Car.fleet_id == fid))).all():
        if other_id != car_id and plate_key(other) == plate_key(plate):
            raise Bad(f"Авто з номером {plate} вже є.")
    inv = None
    if form.get("investor") == "new":
        inv = Investor(fleet_id=fid, name=text(form, "investor_name", 120, "Напишіть ім'я нового інвестора."))
        s.add(inv)
        await s.flush()
    elif form.get("investor"):
        inv = await owned(s, Investor, form["investor"], fid)
    return dict(
        plate=plate, model=text(form, "model", 80, "Вкажіть марку й модель."), investor_id=inv.id if inv else None,
        year=number(form, "year", 2045, "Рік", required=False), vin=text(form, "vin", 32),
        keys_note=text(form, "keys_note", 60), tracker_phone=text(form, "tracker_phone", 32),
        purchase_usd=number(form, "purchase_usd", 10_000_000, "Ціна в доларах", required=False),
        purchase_uah=number(form, "purchase_uah", 500_000_000, "Ціна в гривнях", required=False),
        insurance_until=date(form, "insurance_until", "Страховка", required=False, future=True),
        notes=text(form, "notes", 1000))


@action("/cars/add", "/cars")
async def car_add(req, form):
    async with Session() as s:
        car = Car(fleet_id=req.app[FLEET], status=CarStatus.IDLE, **await car_fields(s, req, form, None))
        s.add(car)
        await s.commit()
    return "Авто додано. Тепер вкажіть водія.", f"/cars/{car.id}"


@action("/cars/{id}/save", "/cars")
async def car_save(req, form):
    async with Session() as s:
        car = await owned(s, Car, req.match_info["id"], req.app[FLEET], *CAR_FULL)
        fields = await car_fields(s, req, form, car.id)
        status = choice(form, "status", CarStatus, "Статус")
        if status == CarStatus.ACTIVE and not current_rental(car):
            raise Bad("Щоб авто було «в оренді», вкажіть водія в блоці «Водій і оренда».")
        for k, v in fields.items():
            setattr(car, k, v)
        if status != car.status:
            await set_status(car, status, today())
        await s.commit()
    return "Дані авто збережено."


def rent_fields(form) -> dict:
    return dict(amount=number(form, "rent", 1_000_000, "Сума оренди"),
                currency=choice(form, "currency", Currency, "Валюта"),
                period=choice(form, "period", RentPeriod, "Період"), today=today())


@action("/cars/{id}/{what:driver|rent|end}", "/cars")
async def car_rental(req, form):
    what = req.match_info["what"]
    async with Session() as s:
        car = await owned(s, Car, req.match_info["id"], req.app[FLEET], *CAR_FULL)
        r = current_rental(car)
        if what == "driver":
            name = text(form, "name", 120, "Напишіть ім'я водія.")
            if r and r.driver.name.lower() == name.lower():
                raise Bad(f"{r.driver.name} вже їздить на цьому авто. Щоб змінити суму, скористайтеся «Змінити оренду».")
            await assign_driver(s, car, name, text(form, "phone", 32), **rent_fields(form),
                                deposit=number(form, "deposit", 1_000_000, "Застава", required=False))
            msg = "Нового водія записано."
        elif not r:
            raise Bad("На цьому авто зараз немає водія.")
        elif what == "rent":
            await change_rent(s, car, **rent_fields(form))
            msg = "Нову суму оренди збережено. Вона діє від сьогодні."
        else:
            await set_status(car, CarStatus.IDLE, today())
            msg = "Оренду завершено, авто у простої."
        await s.commit()
    return msg


# ---- investors ----

@action("/investors/save", "/investors")
async def investor_save(req, form):
    async with Session() as s:
        fields = dict(name=text(form, "name", 120, "Вкажіть ім'я інвестора."), phone=text(form, "phone", 32),
                      fee_per_car=number(form, "fee", 1_000_000, "Комісія", required=False),
                      is_own=form.get("is_own") == "1")
        if form.get("id"):
            inv = await owned(s, Investor, form["id"], req.app[FLEET])
            for k, v in fields.items():
                setattr(inv, k, v)
        else:
            s.add(Investor(fleet_id=req.app[FLEET], **fields))
        await s.commit()
    return "Збережено."


@action("/investors/{id}/payout", "/investors")
async def payout_add(req, form):
    month = str(form.get("month", ""))
    if not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", month):
        raise Bad("Оберіть місяць.")
    async with Session() as s:
        inv = await owned(s, Investor, req.match_info["id"], req.app[FLEET])
        uah = number(form, "uah", 50_000_000, "Сума в гривнях", required=False)
        usd = number(form, "usd", 5_000_000, "Сума в доларах", required=False)
        if not uah and not usd:
            raise Bad("Вкажіть суму виплати.")
        paid_at = date(form, "date", "Дата")
        for amount, cur in ((uah, Currency.UAH), (usd, Currency.USD)):
            if amount:
                await record_payout(s, inv, month, amount, cur, paid_at, req[USER].tg_id)
        await s.commit()
    return "Виплату записано."


@action("/payouts/{id}/delete", "/investors")
async def payout_delete(req, form):
    async with Session() as s:
        await s.delete(await owned(s, Payout, req.match_info["id"], req.app[FLEET]))
        await s.commit()
    return "Запис про виплату видалено."


# ---- drivers ----

@action("/drivers/{id}/save", "/drivers")
async def driver_save(req, form):
    async with Session() as s:
        d = await owned(s, Driver, req.match_info["id"], req.app[FLEET])
        d.name = text(form, "name", 120, "Вкажіть ім'я водія.")
        d.phone, d.notes = text(form, "phone", 32), text(form, "notes", 1000)
        await s.commit()
    return "Дані водія збережено."
