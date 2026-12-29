"""Web panel for the manager. Runs inside the bot process on the same database."""
import logging

from aiogram import Bot

from .. import config

log = logging.getLogger(__name__)


async def start_web(bot: Bot, fleet_id: int):
    """Returns the running server (call .cleanup() to stop) or None. The bot matters more than
    the site: whatever goes wrong here must not stop it."""
    try:
        from aiohttp import web

        from .app import create_app
        # No access log: sign-in links would end up in it.
        runner = web.AppRunner(create_app(bot, fleet_id), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", config.PORT).start()
        log.info("Web panel on port %s, address: %s", config.PORT, config.WEB_URL or "not set")
        return runner
    except Exception:
        log.exception("Web panel did not start, the bot works without it")
        return None
