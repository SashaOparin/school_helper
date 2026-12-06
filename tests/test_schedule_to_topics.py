"""Вход в учёбу из расписания: карточка предмета, темы и домашнее задание."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from config.states import EDITING_DESC, MAIN_MENU
from db import textbook_crud
from handlers import start_handler, topic_menu


SUBJECT_ID = 7


def callback_update(data):
    query = SimpleNamespace(
        data=data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(message_id=5),
    )
    return SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=10),
        effective_chat=SimpleNamespace(id=20),
    )


def callback_context():
    return SimpleNamespace(
        user_data={},
        bot=SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=111))
        ),
    )


def buttons(update):
    markup = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    return [button for row in markup.inline_keyboard for button in row]


def screen_text(update):
    return update.callback_query.edit_message_text.await_args.args[0]


class ScheduleToTopicsTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / "study.db")
        self.db_path_patch = patch.object(textbook_crud, "DB_PATH", self.db_path)
        self.db_path_patch.start()
        self.admin_patch = patch.dict(os.environ, {"ADMIN_IDS": "10"})
        self.admin_patch.start()
        await textbook_crud.ensure_tables()

    async def asyncTearDown(self):
        self.db_path_patch.stop()
        self.admin_patch.stop()
        self.temp_dir.cleanup()

    async def add_book(self, subject="Математика", count=3):
        textbook_id = await textbook_crud.add_textbook(
            10, {"subject": subject, "title": f"Учебник: {subject}"}
        )
        await textbook_crud.add_topics(
            textbook_id, [f"Тема {number}" for number in range(1, count + 1)]
        )
        return textbook_id

    def patch_subject(self, subject="Математика", description=""):
        return patch.object(
            topic_menu,
            "get_schedule_item_by_id",
            new=AsyncMock(
                return_value={
                    "id": SUBJECT_ID,
                    "subject": subject,
                    "description": description,
                }
            ),
        )


class SubjectCardTests(ScheduleToTopicsTestCase):
    async def test_card_has_study_description_and_delete_buttons(self):
        update = SimpleNamespace(
            callback_query=None,
            effective_user=SimpleNamespace(id=10),
            effective_chat=SimpleNamespace(id=20),
        )
        context = SimpleNamespace(
            args=[f"subject_{SUBJECT_ID}"],
            user_data={},
            bot=SimpleNamespace(
                send_message=AsyncMock(
                    return_value=SimpleNamespace(message_id=111)
                )
            ),
        )
        with patch.object(
            start_handler,
            "get_schedule_item_by_id",
            new=AsyncMock(
                return_value={"id": SUBJECT_ID, "subject": "Математика"}
            ),
        ):
            handled = await start_handler._start_subject_edit(update, context)

        self.assertTrue(handled)
        sent = context.bot.send_message.await_args.kwargs
        self.assertIn("Предмет: «Математика»", sent["text"])
        rows = sent["reply_markup"].inline_keyboard
        self.assertEqual(
            [button.text for button in rows[0]], ["Учить по этому предмету"]
        )
        self.assertEqual(rows[0][0].callback_data, f"subj_study:{SUBJECT_ID}")
        self.assertEqual(
            [button.text for button in rows[1]], ["Изменить описание"]
        )
        self.assertEqual(rows[1][0].callback_data, f"subj_desc:{SUBJECT_ID}")
        self.assertEqual([button.text for button in rows[2]], ["🗑 Убрать в архив"])
        self.assertEqual(rows[2][0].callback_data, "request_subject_deletion")
        self.assertEqual(context.user_data["editing_id"], SUBJECT_ID)

    async def test_description_button_opens_editing_prompt(self):
        update = callback_update(f"subj_desc:{SUBJECT_ID}")
        context = callback_context()
        with patch.object(
            start_handler,
            "get_schedule_item_by_id",
            new=AsyncMock(
                return_value={"id": SUBJECT_ID, "subject": "Математика"}
            ),
        ):
            result = await start_handler.edit_subject_description(update, context)

        self.assertEqual(result, EDITING_DESC)
        sent = context.bot.send_message.await_args.kwargs
        self.assertIn("Напиши новое описание", sent["text"])
        self.assertEqual(context.user_data["editing_id"], SUBJECT_ID)
        self.assertEqual(context.user_data["editing_prompt_id"], 111)


class SubjectStudyTests(ScheduleToTopicsTestCase):
    async def test_subject_with_textbook_opens_its_topics(self):
        await self.add_book(count=3)
        update = callback_update(f"subj_study:{SUBJECT_ID}")
        context = callback_context()
        with self.patch_subject():
            result = await topic_menu.open_subject_study(update, context)

        self.assertEqual(result, MAIN_MENU)
        self.assertIn("Непройденные темы: 3", screen_text(update))
        topic_buttons = [
            button for button in buttons(update)
            if button.callback_data.startswith("t:")
        ]
        self.assertEqual(
            [button.text for button in topic_buttons],
            ["Тема 1", "Тема 2", "Тема 3"],
        )
        self.assertFalse(
            any(button.text == "Разобрать домашку" for button in buttons(update))
        )

    async def test_subject_without_textbook_offers_upload(self):
        update = callback_update(f"subj_study:{SUBJECT_ID}")
        context = callback_context()
        with self.patch_subject(subject="Химия"):
            result = await topic_menu.open_subject_study(update, context)

        self.assertEqual(result, MAIN_MENU)
        self.assertIn("Учебник по предмету не загружен.", screen_text(update))
        callbacks = [button.callback_data for button in buttons(update)]
        self.assertIn("book_start", callbacks)
        self.assertIn("main_menu", callbacks)

    async def test_subject_without_textbook_non_admin_sees_notice(self):
        """Ученику без учебника не предлагается загрузка, только уведомление."""
        update = callback_update(f"subj_study:{SUBJECT_ID}")
        context = callback_context()
        with (
            self.patch_subject(subject="Химия"),
            patch.dict(os.environ, {"ADMIN_IDS": ""}),
        ):
            result = await topic_menu.open_subject_study(update, context)

        self.assertEqual(result, MAIN_MENU)
        self.assertIn("Учебник по предмету не загружен.", screen_text(update))
        callbacks = [button.callback_data for button in buttons(update)]
        self.assertNotIn("book_start", callbacks)
        self.assertIn("main_menu", callbacks)

    async def test_description_adds_homework_line_and_ask_button(self):
        await self.add_book(count=2)
        homework = "Решить задачи 5–7 на странице 42."
        update = callback_update(f"subj_study:{SUBJECT_ID}")
        context = callback_context()
        with self.patch_subject(description=homework):
            await topic_menu.open_subject_study(update, context)

        self.assertIn(f"Домашнее задание: {homework}", screen_text(update))
        hw_button = next(
            button for button in buttons(update) if button.text == "Разобрать домашку"
        )
        self.assertEqual(hw_button.callback_data, f"hw_ask:{SUBJECT_ID}")

        update.callback_query.data = hw_button.callback_data
        with self.patch_subject(description=homework):
            result = await topic_menu.ask_homework(update, context)

        self.assertEqual(result, topic_menu.GPT)
        self.assertEqual(context.user_data["topic_title"], homework)
        self.assertIn(f"Домашнее задание: {homework}", screen_text(update))

    async def test_homework_line_is_limited_to_two_hundred_characters(self):
        await self.add_book(count=1)
        homework = "а" * 250
        update = callback_update(f"subj_study:{SUBJECT_ID}")
        context = callback_context()
        with self.patch_subject(description=homework):
            await topic_menu.open_subject_study(update, context)

        line = next(
            row for row in screen_text(update).splitlines()
            if row.startswith("Домашнее задание: ")
        )
        self.assertLessEqual(len(line) - len("Домашнее задание: "), 200)
        self.assertTrue(line.endswith("…"))


if __name__ == "__main__":
    unittest.main()
