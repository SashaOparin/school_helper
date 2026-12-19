"""Run the school bot's shared conversations on MAX."""

import asyncio
from contextlib import suppress
import logging
import os
from pathlib import Path
import signal

from aiohttp import ClientError
from maxapi import Bot
from maxapi.enums.update import UpdateType
from maxapi.exceptions.max import InvalidToken, MaxApiError, MaxConnection
from telegram.ext import ApplicationBuilder, PicklePersistence

from config.settings import load_env, require_max_token
from main_tg import on_error, post_init, register_handlers
from services.max_transport import MaxTransport, max_account_id

logger = logging.getLogger(__name__)
UPDATE_TYPES = (UpdateType.BOT_STARTED, UpdateType.MESSAGE_CREATED, UpdateType.MESSAGE_CALLBACK)
PERSISTENCE_PATH = Path(__file__).resolve().parent / "storage" / "bot_state_max.pickle"


def build_application(transport, persistence_path=None):
    builder = (
        ApplicationBuilder()
        .token("1:school_helper_max")
        .base_url("https://max-adapter.invalid/bot")
        .base_file_url("https://max-adapter.invalid/file/bot")
        .request(transport)
        .updater(None)
        .update_queue(asyncio.Queue(maxsize=256))
    )
    if persistence_path is not None:
        builder = builder.persistence(PicklePersistence(str(persistence_path)))
    application = builder.build()
    application.bot_data["deep_link_domain"] = "max.ru"
    register_handlers(application)
    application.add_error_handler(on_error)
    return application


async def _sleep_or_stop(stop_event: asyncio.Event, seconds: float) -> bool:
    if stop_event.is_set():
        return True
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
        return True
    except asyncio.TimeoutError:
        return False


async def poll(bot, transport, application, stop_event: asyncio.Event | None = None):
    stop = stop_event or asyncio.Event()
    marker = None
    ready = False
    while not stop.is_set():
        request_task = asyncio.create_task(
            bot.get_updates(limit=50, timeout=25, marker=marker, types=UPDATE_TYPES)
        )
        stop_task = asyncio.create_task(stop.wait())
        try:
            done, _ = await asyncio.wait(
                {request_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if stop_task in done:
                request_task.cancel()
                with suppress(asyncio.CancelledError):
                    await request_task
                break
            batch = request_task.result()
        except InvalidToken:
            logger.error("MAX polling: недействительный токен бота (InvalidToken)")
            raise
        except MaxApiError as error:
            logger.warning("MAX polling: MaxApiError HTTP %s", error.code)
            await _sleep_or_stop(stop, 3)
            continue
        except (ClientError, MaxConnection, TimeoutError) as error:
            logger.warning("MAX polling: %s", type(error).__name__)
            await _sleep_or_stop(stop, 2)
            continue
        finally:
            if not stop_task.done():
                stop_task.cancel()
                with suppress(asyncio.CancelledError):
                    await stop_task

        if not ready:
            logger.info("MAX polling started")
            ready = True
        for event in batch.get("updates", ()):
            message = event.get("message") or {}
            callback = event.get("callback") or {}
            sender = message.get("sender") or callback.get("user") or event.get("user") or {}
            logger.info(
                "MAX event: type=%s mid=%s sender=%s payload=%.50s",
                event.get("update_type"),
                (message.get("body") or {}).get("mid") or callback.get("callback_id"),
                sender.get("user_id"),
                callback.get("payload"),
            )
            try:
                for update in transport.updates(event, application.bot):
                    await application.update_queue.put(update)
            except (KeyError, TypeError, ValueError) as error:
                logger.warning(
                    "Unsupported MAX update (%s): %s",
                    type(error).__name__,
                    str(error)[:120],
                )
        marker = batch.get("marker", marker)


async def main():
    load_env()
    admin_ids = os.environ.get("MAX_ADMIN_IDS", "").replace(",", " ").split()
    os.environ["ADMIN_IDS"] = " ".join(
        str(max_account_id(int(part))) for part in admin_ids if part.isdecimal() and int(part) > 0
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, stop_event.set)

    bot = Bot(token=require_max_token())
    bot.set_api_url(os.getenv("MAX_API_URL") or "https://platform-api2.max.ru")
    transport = MaxTransport(bot)
    PERSISTENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
    application = build_application(transport, persistence_path=PERSISTENCE_PATH)
    try:
        async with application:
            application.bot_data["deep_link_domain"] = "max.ru"
            await post_init(application)
            await application.start()
            try:
                await poll(bot, transport, application, stop_event)
            finally:
                await application.stop()
    finally:
        await bot.close_session()


if __name__ == "__main__":
    asyncio.run(main())
