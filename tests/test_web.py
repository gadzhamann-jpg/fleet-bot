"""Web panel: sign-in, access, every page, every form. Real app and DB, fake Telegram."""
import datetime as dt
import io
import re

import pytest
from aiohttp.test_utils import TestClient, TestServer
from openpyxl import load_workbook
from sqlalchemy import func, select

from test_bot import Harness, h  # noqa: F401  (fixture)

from bot import config
from bot.db import Session
from bot.handlers.common import today
from bot.models import (
    Car, CarStatus, ClaimStatus, Driver, Expense, Fleet, Investor, Payment, PaymentClaim, Payout, Role, User,
    WebLogin, WebSession,
)
from bot.services import current_rental, get_car
from bot.web import auth
from bot.web.app import create_app


class Site:
    def __init__(self, client, h):
        self.c, self.h = client, h

    async def get(self, url, status=200):
        r = await self.c.get(url)
        body = (await r.text()).replace("\u00a0", " ")
        assert r.status == status, (url, r.status, body[-400:])
        return body

    async def login(self, uid=111):
        """The way Andriy does it: /site in the bot, then the code on the site."""
        self.h.uid = uid
        code = re.search(r"<code>([\d ]+)</code>", await self.h.text("/site")).group(1)
        return await self.c.post("/login", data={"code": code})

    async def post(self, url, page="/", **data):
        body = await self.get(page)
        data = {"csrf": re.search(r'name="csrf" value="(.*?)"', body).group(1),
                "once": re.search(r'name="once" value="(.*?)"|$', body).group(1) or "", "back": page, **data}
        r = await self.c.post(url, data=data)
        return r.status, (await r.text()).replace("\u00a0", " ")


@pytest.fixture
async def site(h, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "WEB_URL", "http://site.test")
    auth._wrong.clear()
    async with Session() as s:
        fleet_id = (await s.execute(select(Fleet.id))).scalar()
    client = TestClient(TestServer(create_app(h.bot, fleet_id)))
    await client.start_server()
    yield Site(client, h)
    await client.close()


async def one(model, *where):
    async with Session() as s:
        return (await s.execute(select(model).where(*where).order_by(model.id.desc()).limit(1))).scalars().first()


async def count(model):
    async with Session() as s:
        return (await s.execute(select(func.count()).select_from(model))).scalar()


async def rented_car():
    async with Session() as s:
        car_id = (await s.execute(select(Car.id).where(Car.status == CarStatus.ACTIVE).order_by(Car.id))).scalars().first()
        car = await get_car(s, car_id)
    return car, current_rental(car)


# ---- access ----

async def test_everything_closed_without_login(site):
    for route in site.c.server.app.router.routes():
        path = route.resource.canonical
        if path in ("/login", "/enter", "/robots.txt") or path.startswith("/static"):
            continue
        url = path.replace("{id}", "1").replace("{kind}", "expense").replace("{what}", "ok").replace("{n}", "0")
        r = await site.c.request(route.method, url, allow_redirects=False)
        assert r.status == 303 and r.headers["Location"] == "/login", (route.method, url)


async def test_code_login_once_and_headers(site):
    site.h.uid = 111
    text = await site.h.text("/site")
    code = re.search(r"<code>([\d ]+)</code>", text).group(1)
    r = await site.c.post("/login", data={"code": code})
    assert r.status == 200 and "Огляд" in await r.text()
    assert r.headers["X-Frame-Options"] == "DENY" and r.headers["Cache-Control"] == "no-store"
    cookie = r.history[0].cookies[auth.COOKIE]
    assert cookie["httponly"] and cookie["samesite"] == "Lax"
    assert any("Виконано вхід" in t for t in site.h.bot.session.texts())
    async with Session() as s:  # only hashes are stored
        ws = (await s.execute(select(WebSession))).scalars().one()
    assert cookie.value not in (ws.token_hash, ws.csrf)
    site.c.session.cookie_jar.clear()
    r = await site.c.post("/login", data={"code": code})
    assert r.status == 403 and "вже не діє" in await r.text()


async def test_link_login_needs_button_press(site):
    token, _ = await auth.create_login(1, 111, "Андрій")
    for _ in range(2):  # a preview robot opening the link does not use it up
        assert "Увійти" in await site.get(f"/enter?t={token}")
    r = await site.c.post("/enter", data={"t": token})
    assert r.status == 200
    site.c.session.cookie_jar.clear()
    assert (await site.c.post("/enter", data={"t": token})).status == 403
    assert (await site.c.post("/enter", data={})).status == 403


async def test_secure_cookie_on_https(site, monkeypatch):
    monkeypatch.setattr(config, "WEB_URL", "https://site.test")
    token, _ = await auth.create_login(1, 111, "A")
    r = await site.c.post("/enter", data={"t": token}, allow_redirects=False)
    assert r.cookies[auth.COOKIE]["secure"] and "Strict-Transport-Security" in r.headers


async def test_expired_login_and_guessing(site):
    _, code = await auth.create_login(1, 111, "A")
    async with Session() as s:
        (await s.execute(select(WebLogin))).scalars().one().expires_at = dt.datetime(2020, 1, 1)
        await s.commit()
    assert (await site.c.post("/login", data={"code": code})).status == 403
    for _ in range(auth.MAX_WRONG):
        await site.c.post("/login", data={"code": "1"})
    _, code = await auth.create_login(1, 111, "A")
    r = await site.c.post("/login", data={"code": code})
    assert r.status == 403 and "Забагато" in await r.text()


async def test_only_managers(site):
    inv = await one(Investor)
    async with Session() as s:
        s.add_all([User(fleet_id=1, tg_id=222, role=Role.INVESTOR, investor_id=inv.id),
                   User(fleet_id=1, tg_id=333, role=Role.MANAGER)])
        await s.commit()
    site.h.uid = 222
    await site.h.text("/site")
    assert await count(WebLogin) == 0
    assert (await site.login(333)).status == 200
    await site.get("/cars")
    async with Session() as s:  # access taken away: the open site closes at once
        (await s.execute(select(User).where(User.tg_id == 333))).scalars().one().active = False
        await s.commit()
    assert "Код з бота" in await site.get("/cars")


async def test_sign_out(site):
    await site.login()
    await site.post("/logout")
    assert "Код з бота" in await site.get("/")
    await site.login()
    await site.h.click("site_off")
    assert "Код з бота" in await site.get("/") and await count(WebSession) == 0


async def test_forged_requests_rejected(site):
    await site.login()
    before = await count(Payment)
    car, _ = await rented_car()
    data = dict(car=car.id, amount="100", currency="UAH", method="cash", date=str(today()))
    assert (await site.c.post("/payments/save", data=data)).status == 403
    status, _ = await site.post("/payments/save", csrf="wrong", **data)
    assert status == 403
    body = await site.get("/")
    csrf = re.search(r'name="csrf" value="(.*?)"', body).group(1)
    r = await site.c.post("/payments/save", data={**data, "csrf": csrf}, headers={"Origin": "https://evil.test"})
    assert r.status == 403 and await count(Payment) == before


async def test_other_fleet_is_invisible(site):
    async with Session() as s:
        s.add(f := Fleet(name="Інший"))
        await s.flush()
        s.add(inv := Investor(fleet_id=f.id, name="ЧужийІнвестор"))
        s.add(drv := Driver(fleet_id=f.id, name="ЧужийВодій"))
        s.add(car := Car(fleet_id=f.id, plate="XX 0000 XX", model="ЧужеАвто"))
        await s.flush()
        s.add(p := Payment(fleet_id=f.id, car_id=car.id, date=today(), amount=77777))
        s.add(x := Expense(fleet_id=f.id, car_id=car.id, date=today(), amount=88888, photo_file_id="F"))
        await s.commit()
    await site.login()
    for url in (f"/cars/{car.id}", f"/investors/{inv.id}", f"/drivers/{drv.id}", f"/payments?edit={p.id}",
                f"/expenses?edit={x.id}", f"/receipt/expense/{x.id}"):
        await site.get(url, 404)
    for url in ("/", "/cars", "/payments", "/expenses", "/investors", "/drivers"):
        body = await site.get(url)
        assert "Чуж" not in body and "77 777" not in body and "88 888" not in body
    assert (await site.post(f"/payments/{p.id}/delete"))[0] == 404
    assert (await site.post("/payments/save", car=str(car.id), amount="5", currency="UAH", method="cash",
                            date=str(today())))[0] == 404
    assert await one(Payment, Payment.id == p.id)


# ---- pages ----

async def test_all_pages_open(site):
    await site.login()
    car, r = await rented_car()
    urls = ["/", "/?month=2026-11", "/?month=junk", "/cars", "/cars?sold=1", "/payments", "/expenses",
            "/payments?month=2026-11", f"/payments?car={car.id}", "/payments?car=x&edit=&new=9", "/investors",
            "/investors?month=2026-11", "/drivers", f"/drivers/{r.driver_id}"]
    async with Session() as s:
        urls += [f"/cars/{i}" for i in (await s.execute(select(Car.id))).scalars()]
        urls += [f"/investors/{i}?month=2026-11" for i in (await s.execute(select(Investor.id))).scalars()]
    for url in urls:
        body = await site.get(url)
        assert "None" not in body and "Traceback" not in body, url
    for url in ("/cars/999999", "/cars/abc", "/cars/99999999999999", "/nope"):
        await site.get(url, 404)


async def test_user_text_is_escaped(site):
    await site.login()
    car, _ = await rented_car()
    evil = "<script>alert(1)</script>"
    await site.post("/expenses/save", car=str(car.id), amount="10", category="other", charge_to="fleet",
                    date=str(today()), description=evil)
    body = await site.get("/expenses")
    assert evil not in body and "&lt;script&gt;" in body


# ---- forms ----

async def test_payment_add_edit_delete(site):
    await site.login()
    car, r = await rented_car()
    before = await count(Payment)
    ok = dict(car=str(car.id), amount="6 000", currency="UAH", method="card", date=str(today()), note="тест")
    status, body = await site.post("/payments/save", "/payments", **ok)
    assert status == 200 and "Оплату записано" in body and "6 000 грн" in body
    p = await one(Payment)
    assert (p.amount, p.method, p.driver_id, p.source, p.created_by) == (6000, "card", r.driver_id, "web", 111)

    status, body = await site.post("/payments/save", "/payments", **{**ok, "id": str(p.id), "amount": "500", "currency": "USD"})
    assert "виправлено" in body and "$500" in body
    assert await count(Payment) == before + 1

    for bad in ({"amount": "0"}, {"amount": "-5"}, {"amount": "6000.50"}, {"amount": "99999999"}, {"amount": ""},
                {"date": "2099-01-01"}, {"date": "x"}, {"currency": "EUR"}, {"method": "x"}, {"car": ""}):
        status, body = await site.post("/payments/save", "/payments", **{**ok, **bad})
        assert status == 200 and "flash bad" in body, bad
    assert await count(Payment) == before + 1

    await site.post(f"/payments/{p.id}/delete", "/payments")
    assert await count(Payment) == before


async def test_double_click_saves_once(site):
    await site.login()
    car, _ = await rented_car()
    before = await count(Payment)
    body = await site.get("/payments")
    data = {k: re.search(rf'name="{k}" value="(.*?)"', body).group(1) for k in ("csrf", "once")}
    data |= dict(car=str(car.id), amount="6000", currency="UAH", method="cash", date=str(today()))
    for _ in range(2):
        assert (await site.c.post("/payments/save", data=data)).status == 200
    assert await count(Payment) == before + 1


async def test_back_never_leaves_the_site(site):
    await site.login()
    for back in ("https://evil.test", "//evil.test", "/\\evil.test"):
        body = await site.get("/")
        csrf = re.search(r'name="csrf" value="(.*?)"', body).group(1)
        r = await site.c.post("/investors/save", data={"csrf": csrf, "name": "Тест", "back": back}, allow_redirects=False)
        assert r.headers["Location"] == "/investors"


async def test_old_payment_goes_to_driver_of_that_day(site):
    await site.login()
    car, r = await rented_car()
    await site.post(f"/cars/{car.id}/driver", f"/cars/{car.id}", name="Новий Водій", rent="7000", currency="UAH", period="week")
    ok = dict(car=str(car.id), amount="6000", currency="UAH", method="cash")
    await site.post("/payments/save", **ok, date=str(today() - dt.timedelta(days=5)))
    assert (await one(Payment)).driver_id == r.driver_id
    await site.post("/payments/save", **ok, date=str(today()))
    assert (await one(Payment)).driver_id == (await one(Driver)).id != r.driver_id


async def test_claims_from_site(site):
    await site.login()
    car, r = await rented_car()
    async def claim():
        async with Session() as s:
            s.add(cl := PaymentClaim(fleet_id=1, car_id=car.id, driver_id=r.driver_id, tg_id=555, date=today(), amount=4321))
            await s.commit()
        return cl.id
    before = await count(Payment)
    a = await claim()
    assert "4 321 грн" in await site.get("/")
    assert "зараховано" in (await site.post(f"/claims/{a}/ok"))[1]
    assert "вже опрацьовано" in (await site.post(f"/claims/{a}/ok"))[1]
    assert await count(Payment) == before + 1
    assert any("зараховано" in t for t in site.h.bot.session.texts())
    b = await claim()
    p = await one(Payment)
    await site.post(f"/claims/{b}/dup", payment=str(p.id))
    c = await claim()
    await site.post(f"/claims/{c}/no")
    assert await count(Payment) == before + 1
    async with Session() as s:
        st = [(await s.get(PaymentClaim, i)).status for i in (a, b, c)]
    assert st == [ClaimStatus.CONFIRMED, ClaimStatus.CONFIRMED, ClaimStatus.REJECTED]


async def test_expense_reaches_investor_statement(site):
    await site.login()
    async with Session() as s:
        inv = (await s.execute(select(Investor).where(Investor.is_own.is_(False)).order_by(Investor.id))).scalars().first()
        car = (await s.execute(select(Car).where(Car.investor_id == inv.id))).scalars().first()
    await site.post("/expenses/save", "/expenses", car=str(car.id), amount="2345", category="to", charge_to="investor",
                    date=str(today()), description="масло")
    assert "2 345 грн" in await site.get(f"/investors/{inv.id}")
    x = await one(Expense)
    await site.post(f"/expenses/{x.id}/delete", "/expenses")
    assert await count(Expense) == 0


async def test_payout(site):
    await site.login()
    inv = await one(Investor, Investor.is_own.is_(False))
    url, m = f"/investors/{inv.id}", today().strftime("%Y-%m")
    _, body = await site.post(url + "/payout", url, month=m, uah="1500", usd="100", date=str(today()))
    assert "1 500 грн + $100" in body and await count(Payout) == 2
    assert "Вкажіть суму" in (await site.post(url + "/payout", url, month=m, date=str(today())))[1]
    p = await one(Payout)
    await site.post(f"/payouts/{p.id}/delete", url)
    assert await count(Payout) == 1


async def test_car_life(site):
    await site.login()
    new = dict(plate="ка 1234 вс", model="Prius", investor="new", investor_name="Олена", purchase_uah="400000")
    status, body = await site.post("/cars/add", "/cars", **new)
    assert "Авто додано" in body and "KA 1234 BC" in body
    car = await one(Car)
    url = f"/cars/{car.id}"
    assert "вже є" in (await site.post("/cars/add", "/cars", **{**new, "plate": "KA1234BC"}))[1]
    save = dict(plate=car.plate, model="Prius 30", investor=str(car.investor_id), insurance_until="2027-05-01")
    assert "вкажіть водія" in (await site.post(url + "/save", url, **save, status="active"))[1]
    await site.post(url + "/driver", url, name="Іван Тест", phone="050", rent="6000", currency="UAH", period="week")
    await site.post(url + "/rent", url, rent="450", currency="USD", period="month")
    async with Session() as s:
        c = await get_car(s, car.id)
        r = current_rental(c)
        assert (c.status, r.driver.name, r.rent_amount, r.currency, r.period) == ("active", "Іван Тест", 450, "USD", "month")
        assert len(c.rentals) == 1  # corrected on the same day, no empty history row
    await site.post(url + "/end", url)
    assert "немає водія" in (await site.post(url + "/end", url))[1]
    await site.post(url + "/save", url, **save, status="sold")
    assert "Prius 30" not in await site.get("/cars") and "Prius 30" in await site.get("/cars?sold=1")
    c = await one(Car)
    assert c.insurance_until == dt.date(2027, 5, 1)


async def test_driver_and_investor_edit(site):
    await site.login()
    d = await one(Driver)
    await site.post(f"/drivers/{d.id}/save", f"/drivers/{d.id}", name="Інше Ім'я", phone="067")
    assert (await one(Driver)).name == "Інше Ім'я"
    inv = await one(Investor)
    await site.post("/investors/save", id=str(inv.id), name="Перейменований", fee="0")
    inv = await one(Investor)
    assert (inv.name, inv.fee_per_car, inv.is_own) == ("Перейменований", 0, False)


async def test_excel(site):
    await site.login()
    car, _ = await rented_car()
    await site.post("/expenses/save", car=str(car.id), amount="10", category="other", charge_to="fleet",
                    date=str(today()), description="=1+1")
    r = await site.c.get(f"/export.xlsx?month={today():%Y-%m}")
    wb = load_workbook(io.BytesIO(await r.read()))
    assert wb.sheetnames == ["Авто", "Інвестори", "Оплати", "Витрати", "Виплати"]
    cell = wb["Витрати"]["E2"]
    assert (cell.value, cell.data_type) == ("=1+1", "s")
    assert (await site.c.get("/export.xlsx?month=2030-01")).status == 200  # empty month


async def test_start_failure_does_not_stop_the_bot(h, monkeypatch):  # noqa: F811
    from bot.web import start_web
    monkeypatch.setattr(config, "PORT", 99999)
    assert await start_web(h.bot, 1) is None


async def test_site_command_without_address(h, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "WEB_URL", "")
    assert "ще не увімкнено" in await h.text("/site")
