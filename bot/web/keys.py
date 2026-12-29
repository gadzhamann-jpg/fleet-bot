"""Typed keys for what the application and requests carry."""
from collections import deque

from aiogram import Bot
from aiohttp import web
from jinja2 import Environment

BOT = web.AppKey("bot", Bot)
FLEET = web.AppKey("fleet_id", int)
JINJA = web.AppKey("jinja", Environment)
FLASH = web.AppKey("flash", dict)    # session id -> (kind, text) shown on the next page
ONCE = web.AppKey("once", deque)     # ids of forms already saved
USER = "user"                        # request[USER]: WebSession
