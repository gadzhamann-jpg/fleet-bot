"""aiohttp application: security, sign-in, templates. Pages are in pages.py, forms in actions.py."""
from __future__ import annotations

import datetime as dt
import logging
import secrets
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit

from aiogram import Bot
from aiohttp import web
from jinja2 import Environment, FileSystemLoader

from .. import config
from ..models import EXPENSE_CATEGORIES, CarStatus, ChargeTo, PayMethod, RentPeriod
from ..util import money, money2, month_title
from . import auth
from .keys import BOT, FLASH, FLEET, JINJA, ONCE, USER

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
PUBLIC = {"/login", "/enter", "/robots.txt"}

STATUS = {CarStatus.ACTIVE: "в оренді", CarStatus.IDLE: "простій", CarStatus.REPAIR: "на СТО",
          CarStatus.SOLD: "продано"}
METHOD = {PayMethod.CASH: "готівка", PayMethod.CARD: "картка", PayMethod.UNKNOWN: "не вказано"}
CHARGE = {ChargeTo.INVESTOR: "інвестор", ChargeTo.FLEET: "автопарк", ChargeTo.DRIVER: "водій"}
PERIOD = {RentPeriod.WEEK: "тиждень", RentPeriod.MONTH: "місяць"}

HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                               "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
                               "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "X-Robots-Tag": "noindex, nofollow",
}


def is_https() -> bool:
    return config.WEB_URL.startswith("https://")


def day(d: dt.date | None) -> str:
    return d.strftime("%d.%m.%Y") if d else "—"


def ago(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} день"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return f"{n} дні"
    return f"{n} днів"


def web_money(n, currency: str = "UAH") -> str:
    """Amounts do not break across lines."""
    return money(n, currency).replace(" ", "\u00a0")


def web_money2(uah: int, usd: int) -> str:
    return " + ".join(x.replace(" ", "\u00a0") for x in money2(uah, usd).split(" + "))


def make_env() -> Environment:
    env = Environment(loader=FileSystemLoader(HERE / "templates"), autoescape=True,
                      trim_blocks=True, lstrip_blocks=True)
    env.filters.update(money=web_money, day=day, days=ago, month=month_title)
    version = max(int(p.stat().st_mtime) for p in (HERE / "static").iterdir())
    env.globals.update(money2=web_money2, STATUS=STATUS, METHOD=METHOD, CHARGE=CHARGE, PERIOD=PERIOD,
                       CATEGORIES=EXPENSE_CATEGORIES, FLEET_NAME=config.FLEET_NAME, version=version)
    return env


def render(req: web.Request, template: str, status: int = 200, **ctx) -> web.Response:
    user = req.get(USER)
    if user:
        ctx.update(user=user, csrf=user.csrf, once=secrets.token_urlsafe(12), here=req.path_qs,
                   flash=req.app[FLASH].pop(user.id, None))
    html = req.app[JINJA].get_template(template).render(path=req.path, **ctx)
    return web.Response(text=html, content_type="text/html", status=status)


def same_origin(req: web.Request) -> bool:
    origin = req.headers.get("Origin")
    return origin is None or urlsplit(origin).netloc == req.host


def add_headers(req: web.Request, resp: web.StreamResponse):
    resp.headers.update(HEADERS)
    if is_https():
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    static = req.path.startswith("/static/")
    resp.headers["Cache-Control"] = "public, max-age=604800" if static else "no-store"


@web.middleware
async def security(req: web.Request, handler):
    try:
        resp = await guard(req, handler)
    except web.HTTPException as ex:
        if ex.status in (403, 404) and req.get(USER):
            resp = render(req, "error.html", ex.status, text=ex.text if ex.status == 403 else
                          "Такої сторінки або запису немає. Можливо, запис уже видалили.")
        else:
            add_headers(req, ex)
            raise
    except Exception:
        log.exception("web: %s %s failed", req.method, req.path)
        resp = render(req, "error.html", 500, text="Щось пішло не так. Спробуйте ще раз. Якщо повториться, "
                                                   "напишіть, яку сторінку ви відкривали.")
    add_headers(req, resp)
    return resp


async def guard(req: web.Request, handler):
    if req.path.startswith("/static/"):
        return await handler(req)
    if req.method == "POST" and not same_origin(req):
        raise web.HTTPForbidden(text="Запит з іншого сайту відхилено.")
    if req.path in PUBLIC:
        return await handler(req)
    user = await auth.find_session(req.app[FLEET], req.cookies.get(auth.COOKIE))
    if not user:
        raise web.HTTPSeeOther("/login")
    req[USER] = user
    if req.method == "POST":
        form = await req.post()
        if not secrets.compare_digest(str(form.get("csrf", "")).encode(), user.csrf.encode()):
            raise web.HTTPForbidden(text="Сторінка застаріла. Оновіть її і спробуйте ще раз.")
        # The same form sent twice (double click, "back" and resend) is saved once.
        once, used = str(form.get("once", "")), req.app[ONCE]
        once = once and once + req.path
        if once and once in used:
            req.app[FLASH][user.id] = ("ok", "Цю форму вже збережено.")
            raise web.HTTPSeeOther(back(form))
        if once:
            used.append(once)
        try:
            return await handler(req)
        except web.HTTPSeeOther:
            raise
        except BaseException:
            if once in used:
                used.remove(once)
            raise
    return await handler(req)


def back(form, default: str = "/") -> str:
    """Only paths of this site: 'back' comes from the browser."""
    url = str(form.get("back", ""))
    ok = url.startswith("/") and not url.startswith("//") and "\\" not in url and url.isprintable()
    return url if ok else default


# ---- sign-in ----

async def login_page(req: web.Request):
    if await auth.find_session(req.app[FLEET], req.cookies.get(auth.COOKIE)):
        raise web.HTTPSeeOther("/")
    return render(req, "login.html", bot=await bot_name(req.app), error=None)


async def bot_name(app: web.Application) -> str | None:
    try:
        return (await app[BOT].me()).username
    except Exception:
        return None


async def signed_in(req: web.Request, result: tuple[str, int]):
    cookie, tg_id = result
    try:
        await req.app[BOT].send_message(
            tg_id, "🖥 Виконано вхід на сайт. Якщо це не ви, надішліть /site і натисніть "
                   "«Вийти з сайту на всіх пристроях».")
    except Exception as ex:
        log.warning("sign-in notice to %s failed: %s", tg_id, ex)
    resp = web.HTTPSeeOther("/")
    resp.set_cookie(auth.COOKIE, cookie, max_age=auth.SESSION_DAYS * 86400, httponly=True,
                    secure=is_https(), samesite="Lax", path="/")
    raise resp


async def login_code(req: web.Request):
    form = await req.post()
    error = "Код неправильний або вже не діє. Візьміть новий у боті."
    if auth.too_many_wrong():
        error = "Забагато неправильних кодів. Зачекайте 10 хвилин або увійдіть за посиланням з бота."
    elif result := await auth.exchange(req.app[FLEET], code=str(form.get("code", ""))):
        await signed_in(req, result)
    return render(req, "login.html", 403, bot=await bot_name(req.app), error=error)


async def enter_page(req: web.Request):
    """The link only shows a button: previews and antivirus scanners must not use it up."""
    return render(req, "enter.html", token=req.query.get("t", ""))


async def enter(req: web.Request):
    form = await req.post()
    token = str(form.get("t", ""))
    result = await auth.exchange(req.app[FLEET], token=token) if token else None
    if result:
        await signed_in(req, result)
    return render(req, "login.html", 403, bot=await bot_name(req.app),
                  error="Посилання вже використане або не діє. Візьміть нове в боті.")


async def logout(req: web.Request):
    await auth.sign_out(req[USER].id)
    resp = web.HTTPSeeOther("/login")
    resp.del_cookie(auth.COOKIE, path="/")
    raise resp


async def robots(req: web.Request):
    return web.Response(text="User-agent: *\nDisallow: /\n")


def create_app(bot: Bot, fleet_id: int) -> web.Application:
    from . import actions, export, pages
    app = web.Application(middlewares=[security], client_max_size=256 * 1024)
    app[BOT], app[FLEET], app[JINJA] = bot, fleet_id, make_env()
    app[FLASH], app[ONCE] = {}, deque(maxlen=2000)
    app.router.add_static("/static/", HERE / "static")
    app.add_routes([
        web.get("/robots.txt", robots),
        web.get("/login", login_page), web.post("/login", login_code),
        web.get("/enter", enter_page), web.post("/enter", enter),
        web.post("/logout", logout),
        web.get("/export.xlsx", export.export),
        *pages.routes, *actions.routes,
    ])
    return app
