"""Шаг «Завтра/Послезавтра» только когда расписание даёт учебники."""

import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from db import textbook_crud
from handlers import topic_menu


WEEKDAYS = (
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
)


def day_name(offset: int) -> str:
    return WEEKDAYS[(date.today() + timedelta(days=offset)).weekday()]


def day_date(offset: int) -> str:
    return (date.today() + timedelta(days=offset)).strftime("%d.%m.%Y")


def callback_update(data="topic_start"):
    query = SimpleNamespace(
        data=data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    return SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=10),
        effective_chat=SimpleNamespace(id=20),
    )


def callback_context():
    return SimpleNamespace(
        user_data={},
        bot=SimpleNamespace(send_message=AsyncMock()),
    )


def buttons(update):
    kwargs = update.callback_query.edit_message_text.await_args.kwargs
    return [button for row in kwargs["reply_markup"].inline_keyboard for button in row]


def subject_titles(update):
    return [
        button.text
        for button in buttons(update)
        if button.callback_data.startswith("tsubj:")
    ]


def day_callbacks(update):
    return [
        button.callback_data
        for button in buttons(update)
        if button.callback_data.startswith("tday:")
    ]


def screen_text(update):
    return update.callback_query.edit_message_text.await_args.args[0]


class TopicDayStepTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / "day_step.db")
        self.db_path_patch = patch.object(textbook_crud, "DB_PATH", self.db_path)
        self.db_path_patch.start()
        self.name_patch = patch.object(
            topic_menu, "get_first_name", new=AsyncMock(return_value="")
        )
        self.name_patch.start()
        await textbook_crud.ensure_tables()

    async def asyncTearDown(self):
        self.name_patch.stop()
        self.db_path_patch.stop()
        self.temp_dir.cleanup()

    async def add_book(self, subject):
        return await textbook_crud.add_textbook(
            10, {"subject": subject, "title": f"Учебник: {subject}"}
        )

    async def open_with_schedule(self, update, context, schedule):
        with patch.object(
            topic_menu, "get_schedule_items", new=AsyncMock(return_value=schedule)
        ):
            return await topic_menu.open_topics(update, context)

    async def test_no_schedule_shows_all_subjects_without_day_step(self):
        await self.add_book("Математика")
        await self.add_book("Физика")
        update = callback_update()
        context = callback_context()

        result = await self.open_with_schedule(update, context, [])

        self.assertEqual(result, topic_menu.MAIN_MENU)
        self.assertEqual(subject_titles(update), ["Физика", "Математика"])
        self.assertEqual(day_callbacks(update), [])
        text = screen_text(update)
        self.assertTrue(text.startswith("Над чем поработаем сегодня?"))
        self.assertIn("Выберите предмет:", text)
        self.assertNotIn("По расписанию учебников нет", text)
        self.assertEqual(context.user_data["nav_stack"][-1]["day_offset"], None)

    async def test_schedule_without_matching_textbooks_shows_all_with_note(self):
        await self.add_book("Математика")
        await self.add_book("Физика")
        schedule = [
            {"day": day_name(1), "subject": "Русский язык"},
            {"day": day_name(2), "subject": "История"},
        ]
        update = callback_update()
        context = callback_context()

        await self.open_with_schedule(update, context, schedule)

        self.assertEqual(subject_titles(update), ["Физика", "Математика"])
        self.assertEqual(day_callbacks(update), [])
        text = screen_text(update)
        self.assertIn("По расписанию учебников нет — показаны все загруженные", text)
        self.assertNotIn("Для этого выбора нет предметов", text)
        self.assertEqual(context.user_data["nav_stack"][-1]["day_offset"], None)

    async def test_schedule_with_match_keeps_day_step_and_names_dates(self):
        await self.add_book("Математика")
        await self.add_book("Физика")
        schedule = [
            {"day": day_name(1), "subject": "Математика"},
            {"day": day_name(1), "subject": "Русский язык"},
        ]
        update = callback_update()
        context = callback_context()

        await self.open_with_schedule(update, context, schedule)

        self.assertEqual(day_callbacks(update), ["tday:1", "tday:2", "tday:all"])
        self.assertEqual(subject_titles(update), ["Математика"])
        text = screen_text(update)
        self.assertIn(f"Завтра — предметы по расписанию на {day_date(1)}", text)
        self.assertIn(f"Послезавтра — на {day_date(2)}", text)
        self.assertIn("Все предметы — без учёта расписания", text)
        self.assertIn("Выберите предмет:", text)
        self.assertEqual(context.user_data["nav_stack"][-1]["day_offset"], 1)

    async def test_all_subjects_includes_books_outside_schedule(self):
        await self.add_book("Математика")
        await self.add_book("История")
        schedule = [{"day": day_name(1), "subject": "Математика"}]
        update = callback_update()
        context = callback_context()
        await self.open_with_schedule(update, context, schedule)

        update.callback_query.data = "tday:all"
        await topic_menu.select_day(update, context)

        self.assertEqual(subject_titles(update), ["Математика", "История"])
        self.assertEqual(day_callbacks(update), ["tday:1", "tday:2", "tday:all"])

    async def test_empty_selected_day_falls_back_to_all_books(self):
        await self.add_book("Математика")
        await self.add_book("Физика")
        schedule = [{"day": day_name(1), "subject": "Математика"}]
        update = callback_update()
        context = callback_context()
        await self.open_with_schedule(update, context, schedule)

        update.callback_query.data = "tday:2"
        await topic_menu.select_day(update, context)

        self.assertEqual(subject_titles(update), ["Физика", "Математика"])
        self.assertIn(
            "На этот день по расписанию учебников нет — показаны все загруженные",
            screen_text(update),
        )

    async def test_stale_day_callback_without_schedule_stays_simple(self):
        await self.add_book("Математика")
        await self.add_book("Физика")
        update = callback_update()
        context = callback_context()
        await self.open_with_schedule(update, context, [])

        update.callback_query.data = "tday:1"
        await topic_menu.select_day(update, context)

        self.assertEqual(day_callbacks(update), [])
        self.assertEqual(subject_titles(update), ["Физика", "Математика"])
        self.assertEqual(context.user_data["nav_stack"][-1]["day_offset"], None)


if __name__ == "__main__":
    unittest.main()
