"""Ручное добавление урока без фото и честное «Завершить».

Проверяется разбор строки «номер время предмет кабинет», отказы с понятной
причиной, сохранение урока со status='active' и отказ от ложного успеха,
когда в расписании нет ни одного урока.
"""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite

from config.states import (
    MAIN_MENU,
    MANUAL_DAY,
    MANUAL_PREVIEW,
    MANUAL_TEXT,
    TEMPLES,
)
from db import database
from handlers import schedule as schedule_handlers
from handlers.schedule import parse_manual_lesson


DAY_CALLBACKS = [f"manual_day:{index}" for index in range(1, 8)]


def markup_callbacks(markup):
    return [button.callback_data for row in markup.inline_keyboard for button in row]


def callback_update(data, user_id=10):
    message = SimpleNamespace(message_id=100, reply_text=AsyncMock())
    query = SimpleNamespace(
        data=data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=message,
    )
    return SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=20),
        effective_message=message,
    )


def message_update(text, user_id=10):
    message = SimpleNamespace(text=text, message_id=101, reply_text=AsyncMock())
    return SimpleNamespace(
        callback_query=None,
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=20),
        effective_message=message,
    )


def make_context(user_data=None):
    return SimpleNamespace(
        user_data={} if user_data is None else user_data,
        bot=SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(username=None)),
            send_message=AsyncMock(),
            delete_message=AsyncMock(),
        ),
    )


class ManualLessonParseTests(unittest.TestCase):
    """Чистый разбор строки урока: поля и причины отказа."""

    def test_parses_full_example(self):
        lesson = parse_manual_lesson("2 08:05-08:45 История 12")

        self.assertEqual(
            lesson,
            {
                "subject": "История",
                "number_subject": 2,
                "start_time": "08:05",
                "end_time": "08:45",
                "room": "12",
            },
        )

    def test_parses_without_time(self):
        lesson = parse_manual_lesson("3 География 205")

        self.assertEqual(lesson["number_subject"], 3)
        self.assertEqual(lesson["subject"], "География")
        self.assertEqual(lesson["room"], "205")
        self.assertEqual(lesson["start_time"], "")
        self.assertEqual(lesson["end_time"], "")

    def test_parses_without_room(self):
        lesson = parse_manual_lesson("1 09:00-09:45 Математика")

        self.assertEqual(lesson["subject"], "Математика")
        self.assertEqual(lesson["room"], "")

    def test_parses_multiword_subject_and_room_prefix(self):
        lesson = parse_manual_lesson("4 10:00-10:45 Английский язык каб. 12А")

        self.assertEqual(lesson["subject"], "Английский язык")
        self.assertEqual(lesson["room"], "12А")
        self.assertEqual(lesson["start_time"], "10:00")

    def test_normalizes_one_digit_hour(self):
        lesson = parse_manual_lesson("5 9:00-9:45 Физика")

        self.assertEqual(lesson["start_time"], "09:00")
        self.assertEqual(lesson["end_time"], "09:45")

    def test_rejects_lesson_number_13(self):
        with self.assertRaisesRegex(ValueError, "1 до 12"):
            parse_manual_lesson("13 08:05-08:45 История 12")

    def test_rejects_reversed_time(self):
        with self.assertRaisesRegex(ValueError, "позже"):
            parse_manual_lesson("2 10:00-09:00 История 12")

    def test_rejects_empty_subject(self):
        with self.assertRaisesRegex(ValueError, "Не указан предмет"):
            parse_manual_lesson("2 08:05-08:45")

    def test_rejects_bare_room_without_subject(self):
        with self.assertRaisesRegex(ValueError, "Не указан предмет"):
            parse_manual_lesson("2 08:05-08:45 12")

    def test_rejects_garbage(self):
        with self.assertRaisesRegex(ValueError, "Номер урока"):
            parse_manual_lesson("мусор")

    def test_rejects_empty_input(self):
        with self.assertRaisesRegex(ValueError, "Пустой ввод"):
            parse_manual_lesson("   ")

    def test_rejects_too_long_subject(self):
        with self.assertRaisesRegex(ValueError, "50"):
            parse_manual_lesson("1 08:05-08:45 " + "А" * 51)

    def test_rejects_too_long_room(self):
        with self.assertRaisesRegex(ValueError, "20"):
            parse_manual_lesson("1 08:05-08:45 История каб. " + "1" * 21)


class ManualFlowTests(unittest.IsolatedAsyncioTestCase):
    """Кнопки и состояние сценария ручного добавления."""

    async def test_manual_add_shows_weekdays(self):
        update = callback_update("manual_add")
        context = make_context()

        state = await schedule_handlers.manual_add(update, context)

        self.assertEqual(state, MANUAL_DAY)
        kwargs = update.callback_query.edit_message_text.await_args.kwargs
        self.assertIn("Выбери день недели", kwargs["text"])
        data = markup_callbacks(kwargs["reply_markup"])
        for callback in DAY_CALLBACKS:
            self.assertIn(callback, data)
        self.assertIn("manual_cancel", data)

    async def test_manual_day_prompts_for_text(self):
        update = callback_update("manual_day:2")
        context = make_context()

        state = await schedule_handlers.manual_day(update, context)

        self.assertEqual(state, MANUAL_TEXT)
        self.assertEqual(context.user_data["manual_day"], "вторник")
        text = update.callback_query.edit_message_text.await_args.kwargs["text"]
        self.assertIn("Напиши урок в формате", text)
        self.assertIn("2 08:05-08:45 История 12", text)

    async def test_invalid_day_callback_keeps_picker(self):
        update = callback_update("manual_day:8")
        context = make_context()

        state = await schedule_handlers.manual_day(update, context)

        self.assertEqual(state, MANUAL_DAY)
        self.assertNotIn("manual_day", context.user_data)
        update.callback_query.answer.assert_awaited_once()
        self.assertTrue(
            update.callback_query.answer.await_args.kwargs.get("show_alert")
        )

    async def test_bad_text_repeats_prompt_without_saving(self):
        update = message_update("2 10:00-09:00 История 12")
        context = make_context({"manual_day": "вторник"})

        with patch.object(
            schedule_handlers, "add_schedule_items", new=AsyncMock()
        ) as add:
            state = await schedule_handlers.manual_lesson_text(update, context)

        self.assertEqual(state, MANUAL_TEXT)
        text = update.effective_message.reply_text.await_args.args[0]
        self.assertIn("позже", text)
        self.assertNotIn("manual_lesson", context.user_data)
        add.assert_not_awaited()

    async def test_valid_text_shows_preview(self):
        update = message_update("2 08:05-08:45 История 12")
        context = make_context({"manual_day": "вторник"})

        state = await schedule_handlers.manual_lesson_text(update, context)

        self.assertEqual(state, MANUAL_PREVIEW)
        self.assertEqual(
            context.user_data["manual_lesson"],
            {
                "subject": "История",
                "number_subject": 2,
                "start_time": "08:05",
                "end_time": "08:45",
                "room": "12",
            },
        )
        kwargs = update.effective_message.reply_text.await_args.kwargs
        self.assertIn("Вторник", update.effective_message.reply_text.await_args.args[0])
        self.assertEqual(
            markup_callbacks(kwargs["reply_markup"]),
            ["manual_save", "manual_cancel"],
        )

    async def test_schedule_screen_has_manual_button_when_empty(self):
        update = callback_update("open_schedule")
        context = make_context()

        with patch.object(
            schedule_handlers, "get_schedule_items", new=AsyncMock(return_value=[])
        ), patch.object(
            schedule_handlers, "_send_schedule_parts", new=AsyncMock()
        ) as sender:
            state = await schedule_handlers.open_schedule(update, context)

        self.assertEqual(state, TEMPLES)
        parts, markup = sender.await_args.args[2], sender.await_args.args[3]
        self.assertIn("вручную", parts[0])
        self.assertIn("manual_add", markup_callbacks(markup))

    async def test_upload_screen_has_manual_button(self):
        update = callback_update("start_schedule")

        state = await schedule_handlers.start_schedule(update, make_context())

        self.assertEqual(state, TEMPLES)
        kwargs = update.callback_query.edit_message_text.await_args.kwargs
        self.assertIn("manual_add", markup_callbacks(kwargs["reply_markup"]))


class ManualSaveDbTests(unittest.IsolatedAsyncioTestCase):
    """Сохранение ручного урока в настоящую SQLite-базу."""

    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_cwd = os.getcwd()
        os.chdir(self.temp_dir.name)
        await database.create_tables(None)

    async def asyncTearDown(self):
        os.chdir(self.old_cwd)
        self.temp_dir.cleanup()

    async def _row(self, tg_id=10):
        async with aiosqlite.connect("lead.db") as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT * FROM schedule WHERE tg_id = ?", (tg_id,)
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def test_manual_save_writes_active_row(self):
        update = callback_update("manual_save")
        context = make_context(
            {
                "manual_day": "вторник",
                "manual_lesson": {
                    "subject": "История",
                    "number_subject": 2,
                    "start_time": "08:05",
                    "end_time": "08:45",
                    "room": "12",
                },
            }
        )

        with patch.object(
            schedule_handlers, "open_schedule", new=AsyncMock(return_value=TEMPLES)
        ) as opener:
            state = await schedule_handlers.manual_save(update, context)

        self.assertEqual(state, TEMPLES)
        opener.assert_awaited_once()
        row = await self._row()
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["day"], "вторник")
        self.assertEqual(row["subject"], "История")
        self.assertEqual(row["number_subject"], 2)
        self.assertEqual(row["start_time"], "08:05")
        self.assertEqual(row["end_time"], "08:45")
        self.assertEqual(row["room"], "12")
        self.assertNotIn("manual_day", context.user_data)
        self.assertNotIn("manual_lesson", context.user_data)


class ScheduleAddedHonestyTests(unittest.IsolatedAsyncioTestCase):
    """«Завершить» не рапортует об успехе, если уроков нет."""

    async def test_zero_lessons_shows_warning_not_success(self):
        update = callback_update("schedule_added")
        context = make_context()

        with patch.object(
            schedule_handlers,
            "get_schedule_items",
            new=AsyncMock(return_value=[]),
        ) as getter, patch.object(
            schedule_handlers, "main_menu", new=AsyncMock()
        ) as menu:
            state = await schedule_handlers.schedule_added(update, context)

        self.assertEqual(state, TEMPLES)
        getter.assert_awaited_once_with(10)
        text = update.callback_query.edit_message_text.await_args.kwargs["text"]
        self.assertIn("Вы ещё не добавили ни одного урока", text)
        self.assertIn("Пришлите фото или добавьте вручную", text)
        self.assertNotIn("успешно", text)
        menu.assert_not_awaited()

    async def test_lessons_present_reports_success(self):
        update = callback_update("schedule_added")
        context = make_context()
        rows = [{"subject": "Математика", "status": "active"}]

        with patch.object(
            schedule_handlers,
            "get_schedule_items",
            new=AsyncMock(return_value=rows),
        ), patch.object(
            schedule_handlers, "open_schedule", new=AsyncMock(return_value=TEMPLES)
        ) as opened, patch.object(
            schedule_handlers, "main_menu", new=AsyncMock(return_value=MAIN_MENU)
        ) as menu:
            state = await schedule_handlers.schedule_added(update, context)

        self.assertEqual(state, TEMPLES)
        self.assertEqual(opened.await_count, 1)
        self.assertEqual(menu.await_count, 0)


if __name__ == "__main__":
    unittest.main()
