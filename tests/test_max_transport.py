import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

import httpx

from db.users_crud import create_user, get_user
from main_max import build_application
from main_tg import post_init
from services.max_transport import MaxTransport


USER = {"user_id": 917, "first_name": "Аня"}
BOT = {"user_id": 33, "first_name": "Школа", "username": "school_bot", "is_bot": True}
TIMESTAMP = 1_798_000_000_000


def message(mid, text=None, attachments=None, sender=USER):
    return {
        "body": {"mid": mid, "text": text, "attachments": attachments or []},
        "sender": sender,
        "recipient": {"chat_type": "dialog", "chat_id": 2601},
        "timestamp": TIMESTAMP,
    }


class MaxTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        working_directory = Path.cwd()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, working_directory)
        os.chdir(directory.name)
        self.max = SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(model_dump=lambda: BOT)),
            set_my_commands=AsyncMock(),
            send_message=AsyncMock(side_effect=self.send_message),
            edit_message=AsyncMock(return_value=SimpleNamespace(success=True)),
            delete_message=AsyncMock(return_value=SimpleNamespace(success=True)),
            send_callback=AsyncMock(return_value=SimpleNamespace(success=True)),
        )
        self.transport = MaxTransport(self.max)
        self.application = build_application(self.transport)
        await self.application.initialize()
        self.addAsyncCleanup(self.application.shutdown)
        await post_init(self.application)

    def send_message(self, **params):
        mid = f"mid.bot.{self.max.send_message.await_count}"
        body = SimpleNamespace(model_dump=lambda: {"mid": mid, "text": params["text"]})
        return SimpleNamespace(message=SimpleNamespace(body=body, timestamp=TIMESTAMP))

    def updates(self, event_type, **kwargs):
        return list(self.transport.updates({
            "update_type": event_type, "timestamp": TIMESTAMP, **kwargs,
        }, self.application.bot))

    async def test_native_start_class_and_callback_run_shared_onboarding(self):
        self.assertEqual(
            [command.name for command in self.max.set_my_commands.await_args.args],
            ["start", "help", "menu"],
        )
        start, = self.updates("bot_started", user=USER)
        await create_user(USER["user_id"], "telegram-account")
        await self.application.process_update(start)
        self.assertEqual(start.effective_user.id, -USER["user_id"])
        self.assertEqual((await get_user(USER["user_id"]))["username"], "telegram-account")
        self.assertEqual((await get_user(-USER["user_id"]))["first_name"], "Аня")
        greeting = self.max.send_message.await_args.kwargs
        self.assertEqual(greeting["user_id"], USER["user_id"])
        self.assertIn("В каком ты классе", greeting["text"])
        self.max.delete_message.assert_not_awaited()

        class_input, = self.updates("message_created", message=message("mid.class", "7"))
        await self.application.process_update(class_input)
        onboarding = self.max.send_message.await_args.kwargs
        markup, = onboarding["attachments"]
        rows = markup.model_dump()["payload"]["buttons"]
        button = rows[0][0]
        self.assertEqual(button["type"], "callback")

        callback, = self.updates(
            "message_callback",
            callback={"user": USER, "callback_id": "callback-1", "payload": button["payload"]},
            message=message(f"mid.bot.{self.max.send_message.await_count}", onboarding["text"], sender=BOT),
        )
        await self.application.process_update(callback)
        self.assertEqual(self.max.send_callback.await_args.args[0], "callback-1")
        self.assertTrue(self.max.edit_message.called or self.max.send_message.await_count > 3)

    async def test_deep_link_passes_arguments_to_start(self):
        start, = self.updates("bot_started", user=USER, payload="subject_17")
        self.assertEqual(start.message.text, "/start subject_17")
        self.assertEqual(start.message.entities[0].length, len("/start"))

    async def test_grouped_photos_and_pdf_download_route_through_max_media(self):
        media = [
            {"type": "image", "payload": {"url": "https://cdn.max.ru/a.jpg"}},
            {"type": "image", "payload": {"url": "https://cdn.max.ru/b.jpg"}},
            {"type": "file", "filename": "book.pdf", "payload": {"url": "https://cdn.max.ru/book"}},
        ]
        first, second, pdf = self.updates("message_created", message=message("mid.media", attachments=media))
        self.assertNotEqual(first.message.photo[-1].file_id, second.message.photo[-1].file_id)
        self.assertEqual(pdf.message.document.mime_type, "application/pdf")
        self.assertEqual(pdf.message.document.file_name, "book.pdf")

        def download(request):
            self.assertEqual(request.url.host, "cdn.max.ru")
            self.assertNotIn("Authorization", request.headers)
            return httpx.Response(200, content=request.url.path.encode())

        await self.transport._http.aclose()
        self.transport._http = httpx.AsyncClient(transport=httpx.MockTransport(download))
        photo = await second.message.photo[-1].get_file()
        self.assertEqual(await photo.download_as_bytearray(), b"/b.jpg")
        document = await pdf.message.document.get_file()
        self.assertEqual(await document.download_as_bytearray(), b"/book")

    async def test_outgoing_photo_edit_and_delete_use_max_message_id(self):
        path = Path("illustration.jpg")
        path.write_bytes(b"photo bytes")
        photo = await self.application.bot.send_photo(-USER["user_id"], str(path), caption="Рисунок")
        attachment, = self.max.send_message.await_args.kwargs["attachments"]
        self.assertEqual(attachment.buffer, b"photo bytes")
        mid = f"mid.bot.{self.max.send_message.await_count}"
        await photo.edit_text("<b>Тема</b>", parse_mode="HTML")
        self.assertEqual(self.max.edit_message.await_args.args, (mid,))
        self.assertEqual(self.max.edit_message.await_args.kwargs["format"].value, "html")
        await photo.delete()
        self.max.delete_message.assert_awaited_once_with(mid)
