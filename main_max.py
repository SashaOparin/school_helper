"""Run the school bot's shared conversations on MAX."""

import asyncio
import logging
import os

from aiohttp import ClientError
from maxapi import Bot
from maxapi.enums.update import UpdateType
from maxapi.exceptions.max import MaxApiError, MaxConnection
from telegram.ext import ApplicationBuilder

from config.settings import load_env, require_max_token
from main_tg import on_error, post_init, register_handlers
from services.max_transport import MaxTransport, max_account_id

logger = logging.getLogger(__name__)
UPDATE_TYPES = (UpdateType.BOT_STARTED, UpdateType.MESSAGE_CREATED, UpdateType.MESSAGE_CALLBACK)


def build_application(transport):
    application = (
        ApplicationBuilder()
        .token("1:school_helper_max")
        .base_url("https://max-adapter.invalid/bot")
        .base_file_url("https://max-adapter.invalid/file/bot")
        .request(transport)
        .updater(None)
        .update_queue(asyncio.Queue(maxsize=256))
        .build()
    )
    application.bot_data["deep_link_domain"] = "max.ru"
    register_handlers(application)
    application.add_error_handler(on_error)
    return application


async def poll(bot, transport, application):
    marker = None
    ready = False
    while True:
        try:
            batch = await bot.get_updates(limit=50, timeout=25, marker=marker, types=UPDATE_TYPES)
        except (ClientError, MaxApiError, MaxConnection, TimeoutError) as error:
            logger.warning("MAX polling: %s", type(error).__name__)
            await asyncio.sleep(2)
            continue
        if not ready:
            logger.info("MAX polling started")
            ready = True
        for event in batch.get("updates", ()):
            try:
                for update in transport.updates(event, application.bot):
                    await application.update_queue.put(update)
            except (KeyError, TypeError, ValueError) as error:
                logger.warning("Unsupported MAX update: %s", type(error).__name__)
        marker = batch.get("marker", marker)


async def main():
    load_env()
    admin_ids = os.environ.get("MAX_ADMIN_IDS", "").replace(",", " ").split()
    os.environ["ADMIN_IDS"] = " ".join(
        str(max_account_id(int(part))) for part in admin_ids if part.isdecimal() and int(part) > 0
    )

    bot = Bot(token=require_max_token())
    bot.set_api_url(os.getenv("MAX_API_URL") or "https://platform-api2.max.ru")
    transport = MaxTransport(bot)
    application = build_application(transport)
    try:
        async with application:
            await post_init(application)
            await application.start()
            try:
                await poll(bot, transport, application)
            finally:
                await application.stop()
    finally:
        await bot.close_session()


if __name__ == "__main__":
    asyncio.run(main())
