"""Регрессии MAX: доставка ответов модели, страницы PDF и полная выдача учебников."""

import asyncio
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import aiosqlite
from maxapi.exceptions.max import MaxApiError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
from telegram.error import BadRequest

from db import database, programs_crud, textbook_crud, users_crud
from handlers.ui import safe_edit
from main_max import build_application
from main_tg import post_init
from services import default_textbooks, topic_context
from services.max_transport import MaxTransport
from services.toc_store import ensure_tables as ensure_toc_tables

USER = {"user_id": 917, "first_name": "Аня"}
BOT = {"user_id": 33, "first_name": "Школа", "username": "school_bot", "is_bot": True}
TIMESTAMP = 1_798_000_000_000


def max_message(mid, text=""):
    body = SimpleNamespace(model_dump=lambda: {"mid": mid, "text": text, "attachments": []})
    return SimpleNamespace(message=SimpleNamespace(body=body, timestamp=TIMESTAMP))


def max_event(kind, **kwargs):
    return {"update_type": kind, "timestamp": TIMESTAMP, **kwargs}


def message_event(mid, text=None, sender=USER):
    return max_event(
        "message_created",
        message={
            "body": {"mid": mid, "text": text, "attachments": []},
            "sender": sender,
            "recipient": {"chat_type": "dialog", "chat_id": 2601},
            "timestamp": TIMESTAMP,
        },
    )


class MaxReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        working_directory = Path.cwd()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, working_directory)
        os.chdir(directory.name)
        interval_patch = patch("services.max_transport.MIN_SEND_INTERVAL", 0)
        interval_patch.start()
        self.addCleanup(interval_patch.stop)

        self.sent = []
        self.edited = []
        self.max = SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(model_dump=lambda: BOT)),
            set_my_commands=AsyncMock(),
            send_message=AsyncMock(side_effect=self._fake_send),
            edit_message=AsyncMock(side_effect=self._fake_edit),
            delete_message=AsyncMock(return_value=SimpleNamespace(success=True)),
            send_callback=AsyncMock(return_value=SimpleNamespace(success=True)),
        )
        self.transport = MaxTransport(self.max)
        self.application = build_application(self.transport)
        await self.application.initialize()
        self.addAsyncCleanup(self.application.shutdown)
        await post_init(self.application)

    async def _fake_send(self, **params):
        text = params.get("text")
        if text is not None and len(text) >= 4000:
            raise ValueError("text должен быть меньше 4000 символов")
        self.sent.append(params)
        mid = f"mid.bot.{len(self.sent)}"
        return max_message(mid, text or "")

    async def _fake_edit(self, mid, text=None, attachments=None, format=None):
        if text is not None and len(text) >= 4000:
            raise ValueError("text должен быть меньше 4000 символов")
        self.edited.append({"mid": mid, "text": text, "format": format})
        return SimpleNamespace(success=True)

    def updates(self, kind, **kwargs):
        return list(self.transport.updates(max_event(kind, **kwargs), self.application.bot))

    async def test_send_media_group_sends_photos_and_returns_trackable_messages(self):
        streams = []
        for name in ("p1.jpg", "p2.jpg", "p3.jpg"):
            path = Path(name)
            path.write_bytes(b"jpg-" + name.encode())
            streams.append(path.open("rb"))
        try:
            messages = await self.application.bot.send_media_group(
                -USER["user_id"], media=[InputMediaPhoto(s) for s in streams]
            )
        finally:
            for s in streams:
                s.close()
        self.assertEqual(len(messages), 3)
        self.assertEqual(len({m.message_id for m in messages}), 3)
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(len(self.max.send_message.await_args_list), 3)
        first_kwargs = self.max.send_message.await_args_list[0].kwargs
        self.assertEqual(first_kwargs["user_id"], USER["user_id"])
        self.assertEqual(first_kwargs["attachments"][0].buffer, b"jpg-p1.jpg")
        await self.application.bot.delete_message(-USER["user_id"], messages[1].message_id)
        deleted_mid = self.max.delete_message.await_args.args[0]
        self.assertTrue(str(deleted_mid).startswith("mid.bot."))

    async def test_long_text_over_4000_is_split_without_value_error(self):
        text = ("Абзац длинного текста для проверки лимита MAX. " * 20 + "\n\n") * 5
        sent = await self.application.bot.send_message(-USER["user_id"], text)
        self.assertIsNotNone(sent)
        self.assertGreater(len(self.sent), 1)
        self.assertTrue(all(0 < len(call["text"]) < 4000 for call in self.sent))
        self.assertTrue(all(call["format"] is None for call in self.sent))

    async def test_html_rejected_by_max_falls_back_to_plain_for_send_and_edit(self):
        async def reject_html_edit(mid, text=None, attachments=None, format=None):
            self.edited.append({"mid": mid, "text": text, "format": format})
            if format is not None:
                raise RuntimeError("Не удалось отредактировать сообщение")
            return SimpleNamespace(success=True)

        async def reject_html_send(**params):
            if params.get("format") is not None:
                raise MaxApiError(code=400, raw={"code": "proto.payload", "message": "bad tag"})
            return await self._fake_send(**params)

        self.max.edit_message.side_effect = reject_html_edit
        self.max.send_message.side_effect = reject_html_send

        markup = InlineKeyboardMarkup([[InlineKeyboardButton("В меню", callback_data="main_menu")]])
        message = await self.application.bot.send_message(
            -USER["user_id"], "Ответ: k<0 <tg-spoiler>причина</tg-spoiler>", parse_mode="HTML", reply_markup=markup
        )
        self.assertIsNotNone(message)
        self.assertEqual(self.sent[-1]["format"], None)
        self.assertIn("причина", self.sent[-1]["text"])
        self.assertNotIn("<tg-spoiler>", self.sent[-1]["text"])

        result = await self.application.bot.edit_message_text(
            "Ответ: k<0 <tg-spoiler>тайна</tg-spoiler>",
            chat_id=-USER["user_id"],
            message_id=message.message_id,
            parse_mode="HTML",
        )
        self.assertTrue(result)
        self.assertIsNone(self.edited[-1]["format"])
        self.assertIn("тайна", self.edited[-1]["text"])
        self.assertNotIn("<tg-spoiler>", self.edited[-1]["text"])

    async def test_edit_failure_raises_bad_request_so_safe_edit_can_fallback(self):
        query_msg = await self.application.bot.send_message(-USER["user_id"], "Старый экран")

        async def always_reject(mid, text=None, attachments=None, format=None):
            raise RuntimeError("Не удалось отредактировать сообщение")

        self.max.edit_message.side_effect = always_reject
        with self.assertRaises(BadRequest):
            await self.application.bot.edit_message_text(
                "Новый экран", chat_id=-USER["user_id"], message_id=query_msg.message_id
            )

        class FakeQuery:
            def __init__(self, message):
                self.message = message
                self.edit_message_text = AsyncMock(side_effect=BadRequest("no edit"))

        fake_query = FakeQuery(query_msg)
        result = await safe_edit(fake_query, text="Новый экран через fallback")
        self.assertIsNotNone(result)
        self.assertEqual(self.sent[-1]["text"], "Новый экран через fallback")

    async def test_rate_limit_429_is_retried_inside_transport(self):
        calls = 0

        async def limited_send(**params):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise MaxApiError(code=429, raw={"code": "rate.limit"})
            return await self._fake_send(**params)

        self.max.send_message.side_effect = limited_send
        with patch("asyncio.sleep", new=AsyncMock()):
            message = await self.application.bot.send_message(-USER["user_id"], "Привет")
        self.assertIsNotNone(message)
        self.assertEqual(calls, 2)

    def callback_event(self, callback_id, payload):
        return max_event(
            "message_callback",
            callback={"user": USER, "callback_id": callback_id, "payload": payload},
            message={
                "body": {"mid": f"mid.{callback_id}", "text": "Экран", "attachments": []},
                "sender": BOT,
                "recipient": {"chat_type": "dialog", "chat_id": 2601},
                "timestamp": TIMESTAMP,
            },
        )

    async def test_full_assistant_flow_answers_question_in_max(self):
        await self.application.process_update(self.updates("bot_started", user=USER)[0])
        class_input = message_event("m1", "7")
        await self.application.process_update(list(self.transport.updates(class_input, self.application.bot))[0])
        await self.application.process_update(list(self.transport.updates(self.callback_event("cb-onb", "onb_skip"), self.application.bot))[0])
        await self.application.process_update(list(self.transport.updates(self.callback_event("cb-gpt", "gpt_ask"), self.application.bot))[0])

        with (
            patch("handlers.gpt_handlers.llm.ask", new=AsyncMock(return_value="Скорость — это путь, делённый на время.")) as mock_llm,
            patch("handlers.gpt_handlers.get_topic_context", new=AsyncMock(return_value="Скорость тела и пройденное расстояние путь")),
        ):
            question_event = message_event("m-q", "Что такое скорость?")
            await self.application.process_update(list(self.transport.updates(question_event, self.application.bot))[0])
            for _ in range(60):
                await asyncio.sleep(0.05)
                if any(e["text"] and "Скорость — это путь" in e["text"] for e in self.edited):
                    break
            mock_llm.assert_awaited_once()
            self.assertTrue(
                any(e["text"] and "Скорость — это путь, делённый на время." in e["text"] for e in self.edited),
                f"Ответ модели не дошёл до MAX: sent={self.sent}, edited={self.edited}",
            )


class DefaultPartsAndTreeContextTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        working_directory = Path.cwd()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, working_directory)
        os.chdir(directory.name)
        self.db_path = str(Path(directory.name) / "lead.db")
        self.patches = [
            patch.object(database, "DB_PATH", self.db_path, create=True),
            patch.object(programs_crud, "DB_PATH", self.db_path, create=True),
            patch.object(users_crud, "DB_PATH", self.db_path),
            patch.object(textbook_crud, "DB_PATH", self.db_path),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        await database.create_tables(None)
        conn = sqlite3.connect(self.db_path)
        ensure_toc_tables(conn)
        conn.close()

    async def add_catalog_book(self, title, part_dir, body):
        folder = Path(self.temp_dir_path()) / part_dir
        folder.mkdir(parents=True, exist_ok=True)
        pdf = folder / "book.pdf"
        pdf.write_bytes(b"%PDF-1.4 test")
        pdf.with_suffix(".md").write_text(body, encoding="utf-8")
        book_id = await textbook_crud.add_textbook(
            0,
            {
                "subject": "Литература",
                "title": title,
                "author": "Коровина В.Я.",
                "local_path": str(pdf),
                "status": textbook_crud.STATUS_READY,
            },
        )
        conn = sqlite3.connect(self.db_path)
        cur = conn.cursor()
        ch = cur.execute(
            "INSERT INTO toc_nodes (textbook_id, parent_id, level, number, title, position) VALUES (?, NULL, 'chapter', '1', 'Глава первая', 1)",
            (book_id,),
        ).lastrowid
        sec1 = cur.execute(
            "INSERT INTO toc_nodes (textbook_id, parent_id, level, number, title, body, exercises, position) VALUES (?, ?, 'section', '1', 'Читайте не торопясь', ?, '', 1)",
            (book_id, ch, body),
        ).lastrowid
        sec2 = cur.execute(
            "INSERT INTO toc_nodes (textbook_id, parent_id, level, number, title, body, exercises, position) VALUES (?, ?, 'section', '2', 'Повесть о Петре', ?, '', 2)",
            (book_id, ch, body * 2),
        ).lastrowid
        conn.execute(
            "INSERT OR REPLACE INTO structure_ok (textbook_id, ok) VALUES (?, 1)", (book_id,)
        )
        conn.commit()
        conn.close()
        return book_id, (sec1, sec2)

    def temp_dir_path(self):
        return Path.cwd()

    async def test_two_parts_given_with_tree_topics_and_context_readable(self):
        b1, _ = await self.add_catalog_book("Литература. 7 класс. Часть 1", "lit1", "Текст первой части про чтение. " * 20)
        b2, _ = await self.add_catalog_book("Литература. 7 класс. Часть 2", "lit2", "Текст второй части про литературу. " * 20)
        program_id = await programs_crud.create_program(
            name="Литература · 7 класс", grade=7, source=default_textbooks.PROGRAM_SOURCE
        )
        await programs_crud.assign_textbook_to_program(program_id, b1, position=1)
        await programs_crud.assign_textbook_to_program(program_id, b2, position=2)
        await programs_crud.set_program_status(program_id, "active")

        await default_textbooks.give_default_books(-777)
        await default_textbooks.give_default_books(-777)

        books = await textbook_crud.get_textbooks(-777)
        self.assertEqual(len(books), 2)
        self.assertEqual({b["title"] for b in books}, {"Литература. 7 класс. Часть 1", "Литература. 7 класс. Часть 2"})
        for book in books:
            topics = await textbook_crud.get_topics(book["id"])
            self.assertEqual(len(topics), 2)
            self.assertTrue(topics[0]["title"].startswith("§ 1. "))
            excerpt = await topic_context.get_chapter_excerpt(
                -777, topics[0]["title"], textbook_id=book["id"], limit=0
            )
            self.assertIn("Текст ", excerpt)
            self.assertIn("части", excerpt)
            context = await topic_context.get_topic_context(
                -777, topics[1]["title"], textbook_id=book["id"], max_chars=5000
            )
            self.assertIn("части", context)


if __name__ == "__main__":
    unittest.main()


class ScheduleRecognitionRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_llm_error_is_retried_and_later_answer_saved(self):
        import base64 as b64
        import io as _io
        from PIL import Image
        from services import gpt_schedule
        from handlers import schedule as schedule_mod

        good_json = (
            '{"shift": 1, "schedule_items": [{"day": "понедельник", "subject": "Математика", '
            '"start_time": "08:00", "end_time": "08:45", "number_subject": 1, "room": "12"}]}'
        )
        ask = AsyncMock(
            side_effect=[
                gpt_schedule.llm.LLMError("Ошибка обращения к Kimi API: RateLimitError (HTTP 429)"),
                gpt_schedule.llm.LLMError("Ошибка обращения к Kimi API: APITimeoutError"),
                good_json,
            ]
        )
        add = AsyncMock(return_value=1)
        with (
            patch.object(gpt_schedule.llm, "ask_image", new=ask),
            patch.object(gpt_schedule, "add_schedule_items", new=add),
            patch.object(gpt_schedule, "set_user_shift", new=AsyncMock()),
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            added = await gpt_schedule.get_schedule_from_gpt(42, "data:image/jpeg;base64,AA")
        self.assertEqual(added, 1)
        self.assertEqual(ask.await_count, 3)
        self.assertEqual(ask.await_args_list[2].args[1], gpt_schedule.USER_PROMPT)
        add.assert_awaited_once()

    async def test_llm_failures_exhausted_raise_without_db_write(self):
        from services import gpt_schedule

        ask = AsyncMock(side_effect=gpt_schedule.llm.LLMError("HTTP 429"))
        add = AsyncMock()
        with (
            patch.object(gpt_schedule.llm, "ask_image", new=ask),
            patch.object(gpt_schedule, "add_schedule_items", new=add),
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            with self.assertRaises(gpt_schedule.llm.LLMError):
                await gpt_schedule.get_schedule_from_gpt(42, "data:image/jpeg;base64,AA")
        self.assertEqual(ask.await_count, gpt_schedule.MAX_LLM_FAILURES)
        add.assert_not_awaited()

    async def test_schedule_photo_normalized_to_compact_jpeg(self):
        import base64 as b64
        import io as _io
        from PIL import Image
        from handlers.schedule import _encode_schedule_photo

        img = Image.new("RGBA", (3200, 2400), (200, 30, 30, 255))
        buf = _io.BytesIO()
        img.save(buf, format="PNG")
        raw = buf.getvalue()
        data_url = _encode_schedule_photo(raw)
        self.assertTrue(data_url.startswith("data:image/jpeg;base64,"))
        out = Image.open(_io.BytesIO(b64.b64decode(data_url.split(",", 1)[1])))
        self.assertEqual(out.format, "JPEG")
        self.assertEqual(out.mode, "RGB")
        self.assertLessEqual(max(out.size), 2000)

        bad = b"not an image at all"
        fallback = _encode_schedule_photo(bad)
        self.assertEqual(b64.b64decode(fallback.split(",", 1)[1]), bad)


class MaxCallbackAndDeleteTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_callback_answer_and_forbidden_delete_do_not_raise(self):
        from telegram.error import BadRequest

        max_bot = SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(model_dump=lambda: BOT)),
            set_my_commands=AsyncMock(),
            send_callback=AsyncMock(return_value=SimpleNamespace(success=True)),
            delete_message=AsyncMock(
                side_effect=MaxApiError(code=403, raw={"code": "access.denied", "message": "denied"})
            ),
        )
        transport = MaxTransport(max_bot)
        app = build_application(transport)
        await app.initialize()
        self.addAsyncCleanup(app.shutdown)
        await post_init(app)

        sent_msg = max_message("mid.cb.1", "Меню")
        event = max_event(
            "message_callback",
            callback={"user": USER, "callback_id": "cb-real", "payload": "topic_start"},
            message={
                "body": sent_msg.message.body.model_dump(),
                "sender": BOT,
                "recipient": {"chat_type": "dialog", "chat_id": 2601},
                "timestamp": TIMESTAMP,
            },
        )
        update = next(transport.updates(event, app.bot))
        answered = await update.callback_query.answer()
        self.assertTrue(answered)
        self.assertEqual(max_bot.send_callback.await_args.kwargs["notification"], "…")

        transport._messages[777] = "mid.cb.1"
        deleted = await app.bot.delete_message(-USER["user_id"], 777)
        self.assertFalse(deleted)


class QuizDuplicateAndSchedulePlainTests(unittest.IsolatedAsyncioTestCase):
    async def test_quiz_cooldown_blocks_queued_duplicate_start(self):
        import time as _time
        from handlers import victorina_handlers as vh
        from config.states import GET_VICTOR_ANSWER

        questions = [
            {"question": f"Q{i}", "answers": ["А", "Б", "В", "Г"], "correct_answer": "А"}
            for i in range(5)
        ]
        ctx = SimpleNamespace(
            user_data={
                "question_list": questions,
                "num_quest": 0,
                "quiz_last_started_at": _time.monotonic(),
            }
        )
        upd = SimpleNamespace(callback_query=None, effective_message=None)
        with patch.object(vh, "get_victorina", new=AsyncMock()) as get_db:
            state = await vh.victor_asver(upd, ctx)
        self.assertEqual(state, GET_VICTOR_ANSWER)
        get_db.assert_not_awaited()

    async def test_quiz_stale_message_click_ignored_and_again_reshuffles(self):
        from handlers import victorina_handlers as vh
        from config.states import GET_VICTOR_ANSWER

        questions = [
            {"question": f"Q{i}", "answers": ["А", "Б", "В", "Г"], "correct_answer": "А"}
            for i in range(5)
        ]
        ctx = SimpleNamespace(
            user_data={
                "question_list": questions,
                "num_quest": 0,
                "win": 0,
                "wrong_answers": [],
                "quiz_active_message_id": 500,
            }
        )
        query = SimpleNamespace(
            data="v:0:0.",
            message=SimpleNamespace(id=499, message_id=499),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        upd = SimpleNamespace(
            callback_query=query,
            effective_chat=SimpleNamespace(id=10),
            effective_user=SimpleNamespace(id=-10),
        )
        state = await vh.get_ansver(upd, ctx)
        self.assertEqual(state, GET_VICTOR_ANSWER)
        self.assertEqual(ctx.user_data["win"], 0)
        self.assertEqual(ctx.user_data["num_quest"], 0)
        query.edit_message_text.assert_not_awaited()

        ctx.user_data["quiz_active_message_id"] = None
        with patch.object(vh.random, "shuffle", wraps=vh.random.shuffle) as shuf:
            with patch.object(vh, "ask_question", new=AsyncMock(return_value=GET_VICTOR_ANSWER)):
                await vh.victor_again(SimpleNamespace(callback_query=query), ctx)
        self.assertEqual(shuf.call_count, 5)

    async def test_schedule_max_is_day_buttons_without_links_and_tg_keeps_links(self):
        from handlers import schedule as sh

        items = [
            {
                "id": 1,
                "subject": "География",
                "day": "среда",
                "number_subject": 2,
                "start_time": "08:55",
                "end_time": "09:35",
                "status": "active",
                "room": "12",
                "description": "",
            }
        ]
        for domain, expect_links in (("max.ru", False), ("t.me", True)):
            query = SimpleNamespace(
                data="open_schedule",
                message=SimpleNamespace(message_id=10),
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            upd = SimpleNamespace(
                callback_query=query,
                effective_user=SimpleNamespace(id=42),
                effective_chat=SimpleNamespace(id=-42),
            )
            bot = SimpleNamespace(
                get_me=AsyncMock(return_value=SimpleNamespace(username="some_bot")),
                send_message=AsyncMock(return_value=SimpleNamespace(message_id=11)),
            )
            ctx = SimpleNamespace(
                user_data={},
                bot_data={"deep_link_domain": domain},
                bot=bot,
            )
            with patch.object(sh, "get_schedule_items", new=AsyncMock(return_value=items)):
                state = await sh.open_schedule(upd, ctx)
            self.assertIsNotNone(state)
            call_kw = query.edit_message_text.await_args.kwargs
            text = call_kw.get("text") or (query.edit_message_text.await_args.args[0] if query.edit_message_text.await_args.args else "")
            if expect_links:
                self.assertEqual(call_kw.get("parse_mode"), "HTML")
                self.assertIn("<a href=", text)
            else:
                self.assertIsNone(call_kw.get("parse_mode"))
                self.assertNotIn("<a", text)
                self.assertNotIn("<i>", text)
                self.assertNotIn("http", text)
                self.assertNotIn("Нажмите на урок", text)
                self.assertIn("Расписание", text)
                rows = call_kw["reply_markup"].inline_keyboard
                self.assertEqual([b.text for row in rows for b in row], ["Среда", "В главное меню"])
                callbacks = [
                    button.callback_data
                    for row in rows
                    for button in row
                ]
                self.assertEqual(callbacks, ["schday:2", "main_menu"])


class MaxDetectionAfterPersistenceTests(unittest.TestCase):
    def test_max_context_detected_by_transport_when_bot_data_wiped(self):
        from handlers.schedule import _is_max_context

        max_bot = SimpleNamespace()
        transport = MaxTransport(max_bot)
        bot = SimpleNamespace(request=transport)
        ctx = SimpleNamespace(bot=bot, bot_data={})
        self.assertTrue(_is_max_context(ctx))
