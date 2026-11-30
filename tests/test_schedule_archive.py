"""Мягкое удаление уроков: архив, возврат и отображение.

Урок не удаляется из таблицы: он получает status='archived', остаётся
видимым в блоке «Архив (неактивные):» и возвращается кнопкой
«Вернуть в расписание».
"""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite
from telegram.error import TelegramError

from db import database, schedule_crud
from handlers import schedule as schedule_handlers
from handlers import start_handler


LEGACY_SCHEMA = """
CREATE TABLE schedule(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject TEXT,
    tg_id INTEGER,
    day TEXT,
    number_subject INTEGER,
    start_time TEXT,
    end_time TEXT,
    room TEXT NOT NULL DEFAULT '',
    description TEXT DEFAULT ''
)
"""


def schedule_row(
    row_id,
    subject,
    number,
    start,
    status,
    *,
    day="понедельник",
    tg_id=10,
    end="09:45",
):
    return {
        "id": row_id,
        "subject": subject,
        "tg_id": tg_id,
        "day": day,
        "number_subject": number,
        "start_time": start,
        "end_time": end,
        "room": "",
        "description": "",
        "status": status,
    }


def markup_callbacks(markup):
    return [button.callback_data for row in markup.inline_keyboard for button in row]


def markup_texts(markup):
    return [button.text for row in markup.inline_keyboard for button in row]


def callback_update(data="open_schedule", user_id=10):
    query = SimpleNamespace(
        data=data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(message_id=100),
    )
    return SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=20),
        effective_message=None,
    )


def callback_context():
    bot = SimpleNamespace(
        get_me=AsyncMock(side_effect=TelegramError("нет бота")),
        send_message=AsyncMock(),
        delete_message=AsyncMock(),
    )
    return SimpleNamespace(user_data={}, bot=bot)


class ScheduleArchiveDbTests(unittest.IsolatedAsyncioTestCase):
    """Миграция старой базы и операции архива на реальном SQLite."""

    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_cwd = os.getcwd()
        os.chdir(self.temp_dir.name)
        async with aiosqlite.connect("lead.db") as db:
            await db.executescript(LEGACY_SCHEMA)
            await db.executemany(
                "INSERT INTO schedule "
                "(subject, tg_id, day, number_subject, start_time, end_time, "
                "room, description) VALUES (?,?,?,?,?,?,?,?)",
                [
                    ("Математика", 10, "понедельник", 1, "09:00", "09:45", "12", ""),
                    ("Русский язык", 10, "понедельник", 2, "10:00", "10:45", "", ""),
                    ("История", 11, "вторник", 1, "09:00", "09:45", "", ""),
                ],
            )
            await db.commit()
        # Старая база без колонки status — миграция должна добавить её на месте.
        await database.create_tables(None)
        self.math_id = await self._id_by_subject("Математика")
        self.russian_id = await self._id_by_subject("Русский язык")

    async def asyncTearDown(self):
        os.chdir(self.old_cwd)
        self.temp_dir.cleanup()

    async def _id_by_subject(self, subject):
        async with aiosqlite.connect("lead.db") as db:
            cursor = await db.execute(
                "SELECT id FROM schedule WHERE subject = ?", (subject,)
            )
            row = await cursor.fetchone()
            return row[0]

    async def _schedule_row(self, subject_id):
        async with aiosqlite.connect("lead.db") as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT * FROM schedule WHERE id = ?", (subject_id,)
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def test_migration_adds_status_and_marks_old_rows_active(self):
        """PRAGMA показывает status, а все старые строки становятся active."""
        async with aiosqlite.connect("lead.db") as db:
            cursor = await db.execute("PRAGMA table_info(schedule)")
            columns = {row[1]: row for row in await cursor.fetchall()}
            cursor = await db.execute("SELECT COUNT(*) FROM schedule")
            total = (await cursor.fetchone())[0]

        self.assertIn("status", columns)
        self.assertEqual(columns["status"][4], "'active'")  # dflt_value
        self.assertEqual(columns["status"][3], 1)  # NOT NULL
        self.assertEqual(total, 3)
        for subject_id in (self.math_id, self.russian_id):
            self.assertEqual(
                (await self._schedule_row(subject_id))["status"], "active"
            )

    async def test_archive_keeps_row_and_its_fields(self):
        """Архив не удаляет строку: номер урока и предмет остаются."""
        archived = await schedule_crud.archive_schedule_item(10, self.math_id)
        self.assertTrue(archived)

        row = await self._schedule_row(self.math_id)
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "archived")
        self.assertEqual(row["subject"], "Математика")
        self.assertEqual(row["number_subject"], 1)
        # Повторный архив и чужой владелец — False, строка на месте.
        self.assertFalse(
            await schedule_crud.archive_schedule_item(10, self.math_id)
        )
        self.assertFalse(
            await schedule_crud.archive_schedule_item(11, self.math_id)
        )

    async def test_delete_schedule_item_wrapper_archives(self):
        """Старая delete_schedule_item теперь уводит урок в архив."""
        self.assertTrue(
            await schedule_crud.delete_schedule_item(10, self.russian_id)
        )
        row = await self._schedule_row(self.russian_id)
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "archived")

    async def test_restore_returns_lesson_to_active(self):
        """Вернуть в расписание: status снова active, повтор — False."""
        await schedule_crud.archive_schedule_item(10, self.math_id)
        self.assertTrue(
            await schedule_crud.restore_schedule_item(10, self.math_id)
        )
        self.assertEqual(
            (await self._schedule_row(self.math_id))["status"], "active"
        )
        self.assertFalse(
            await schedule_crud.restore_schedule_item(10, self.math_id)
        )

    async def test_get_schedule_items_hides_archive_by_default(self):
        """Экраны учёбы получают только активные уроки."""
        await schedule_crud.archive_schedule_item(10, self.math_id)

        active_only = await schedule_crud.get_schedule_items(10)
        everything = await schedule_crud.get_schedule_items(
            10, include_archived=True
        )

        self.assertEqual([row["subject"] for row in active_only], ["Русский язык"])
        self.assertEqual(len(everything), 2)

    async def test_render_puts_archive_below_active(self):
        """Активные сверху, архив внизу с пометкой и сохранённым номером."""
        items = [
            schedule_row(1, "Литература", 1, "08:00", "archived", end="08:45"),
            schedule_row(2, "Математика", 2, "09:00", "active"),
        ]

        parts = schedule_handlers.render_schedule(items)

        text = "\n".join(parts)
        active_part, separator, archive_part = text.partition("Архив (неактивные):")
        self.assertTrue(separator, text)
        self.assertIn("2. 09:00–09:45 · Математика", active_part)
        self.assertNotIn("Литература", active_part)
        self.assertIn(
            "• Понедельник · урок 1 · 08:00–08:45 · Литература — неактивен",
            archive_part,
        )

    async def test_archived_card_has_no_study_button(self):
        """У архивного урока нет «Учить по этому предмету», есть возврат."""
        archived = start_handler._subject_card_markup(7, archived=True)
        active = start_handler._subject_card_markup(7)

        self.assertNotIn("subj_study:7", markup_callbacks(archived))
        self.assertIn("restore_subject:7", markup_callbacks(archived))
        self.assertIn("Вернуть в расписание", markup_texts(archived))
        self.assertIn("subj_study:7", markup_callbacks(active))
        self.assertNotIn("restore_subject:7", markup_callbacks(active))
        self.assertEqual(
            [button.text for button in active.inline_keyboard[2]], ["🗑 Убрать в архив"]
        )

    async def test_open_schedule_requests_archive_and_shows_restore(self):
        """Экран расписания читает архив и даёт кнопку возврата."""
        items = [
            schedule_row(1, "Математика", 1, "09:00", "active"),
            schedule_row(2, "Литература", 3, "10:00", "archived"),
        ]
        update = callback_update()
        context = callback_context()

        with patch.object(
            schedule_handlers,
            "get_schedule_items",
            new=AsyncMock(return_value=items),
        ) as getter, patch.object(
            schedule_handlers, "_send_schedule_parts", new=AsyncMock()
        ) as sender:
            await schedule_handlers.open_schedule(update, context)

        getter.assert_awaited_once_with(10, include_archived=True)
        parts, markup = sender.await_args.args[2], sender.await_args.args[3]
        text = "\n".join(parts)
        self.assertIn("Архив (неактивные):", text)
        self.assertIn("Литература — неактивен", text)
        self.assertIn("restore_subject:2", markup_callbacks(markup))
        self.assertNotIn("subj_study:2", markup_callbacks(markup))


if __name__ == "__main__":
    unittest.main()
