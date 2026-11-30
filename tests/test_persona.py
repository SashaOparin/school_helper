"""Персонализация: имя ученика хранится в БД и используется в ключевых экранах."""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from config.states import GET_CLASS, MAIN_MENU
from db import database, users_crud
from handlers import gpt_handlers, main_menu_handlers, start_handler, topic_menu
from handlers import victorina_handlers


OLD_USERS_SCHEMA = """
CREATE TABLE users(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    id_tg INTEGER UNIQUE,
    username TEXT NULL,
    class INTEGER NULL,
    shift INTEGER NULL,
    onboarding_done INTEGER DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
)
"""


def make_users_table(path, first_name=None):
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            id_tg INTEGER UNIQUE,
            username TEXT NULL,
            class INTEGER NULL,
            shift INTEGER NULL,
            onboarding_done INTEGER DEFAULT 0,
            first_name TEXT DEFAULT '',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        "INSERT INTO users (id_tg, username, first_name) VALUES (?,?,?)",
        (1, "nick", first_name),
    )
    conn.commit()
    conn.close()


def callback_update(data="topic_start"):
    query = SimpleNamespace(
        data=data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(id=55, message_id=55),
    )
    return SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=1),
        effective_chat=SimpleNamespace(id=2),
    )


def callback_context(user_data=None, name=""):
    context = SimpleNamespace(
        user_data=dict(user_data or {}),
        bot=SimpleNamespace(send_message=AsyncMock(), delete_message=AsyncMock()),
        job_queue=None,
    )
    return context


def edited_text(update):
    call = update.callback_query.edit_message_text.await_args
    return call.kwargs.get("text") or call.args[0]


class MigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_create_tables_adds_first_name_and_keeps_old_rows(self):
        """Копия старой базы получает колонку, а записи остаются на месте."""
        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = os.getcwd()
            os.chdir(tmp)
            try:
                conn = sqlite3.connect("lead.db")
                conn.execute(OLD_USERS_SCHEMA)
                conn.execute(
                    "INSERT INTO users (id_tg, username, class) VALUES (?,?,?)",
                    (555, "nick", 7),
                )
                conn.commit()
                conn.close()

                await database.create_tables(None)

                conn = sqlite3.connect("lead.db")
                columns = {
                    row[1] for row in conn.execute("PRAGMA table_info(users)")
                }
                row = conn.execute(
                    "SELECT id_tg, username, class, first_name FROM users"
                ).fetchone()
                conn.close()
            finally:
                os.chdir(old_cwd)

        self.assertIn("first_name", columns)
        self.assertEqual(row, (555, "nick", 7, ""))


class FirstNameStorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / "users.db")
        make_users_table(self.db_path, first_name="")
        self.db_patch = patch.object(users_crud, "DB_PATH", self.db_path)
        self.db_patch.start()

    async def asyncTearDown(self):
        self.db_patch.stop()
        self.temp_dir.cleanup()

    async def test_set_first_name_trims_to_40_symbols(self):
        long_name = "  " + "Я" * 45 + "  "
        saved = await users_crud.set_first_name(1, long_name)

        user = await users_crud.get_user(1)
        self.assertTrue(saved)
        self.assertEqual(user["first_name"], "Я" * 40)
        self.assertEqual(await users_crud.get_first_name(1), "Я" * 40)

    async def test_empty_first_name_does_not_overwrite(self):
        await users_crud.set_first_name(1, "Ученик")

        self.assertFalse(await users_crud.set_first_name(1, "   "))
        self.assertFalse(await users_crud.set_first_name(1, None))
        self.assertEqual(await users_crud.get_first_name(1), "Ученик")
        self.assertEqual((await users_crud.get_user(1))["first_name"], "Ученик")


class StartGreetingTests(unittest.IsolatedAsyncioTestCase):
    def start_update(self, first_name):
        return SimpleNamespace(
            message=None,
            effective_user=SimpleNamespace(
                id=1, username="nick", first_name=first_name
            ),
            effective_chat=SimpleNamespace(id=2),
        )

    async def test_greeting_uses_student_name_and_saves_it(self):
        update = self.start_update("Ученик")
        context = SimpleNamespace(
            args=[], user_data={}, bot=SimpleNamespace(send_message=AsyncMock())
        )
        create_user = AsyncMock()
        set_first_name = AsyncMock()
        with (
            patch.object(start_handler, "get_user", new=AsyncMock(return_value=None)),
            patch.object(start_handler, "create_user", new=create_user),
            patch.object(start_handler, "set_first_name", new=set_first_name),
        ):
            result = await start_handler.start(update, context)

        sent = context.bot.send_message.await_args.kwargs["text"]
        self.assertEqual(result, GET_CLASS)
        self.assertEqual(sent, "Привет, Ученик! В каком ты классе учишься?")
        set_first_name.assert_awaited_once_with(1, "Ученик")

    async def test_greeting_without_name_is_neutral(self):
        update = self.start_update(None)
        context = SimpleNamespace(
            args=[], user_data={}, bot=SimpleNamespace(send_message=AsyncMock())
        )
        with (
            patch.object(start_handler, "get_user", new=AsyncMock(return_value=None)),
            patch.object(start_handler, "create_user", new=AsyncMock()),
            patch.object(start_handler, "set_first_name", new=AsyncMock()),
        ):
            await start_handler.start(update, context)

        sent = context.bot.send_message.await_args.kwargs["text"]
        self.assertEqual(sent, "Привет! В каком ты классе учишься?")
        self.assertNotIn("None", sent)


class ClassStepTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_users_class_saves_name(self):
        update = SimpleNamespace(
            effective_message=SimpleNamespace(text="7"),
            effective_user=SimpleNamespace(
                id=101, first_name="Ученик", full_name="Ученик"
            ),
            effective_chat=SimpleNamespace(id=202),
        )
        context = SimpleNamespace(
            user_data={}, bot=SimpleNamespace(send_message=AsyncMock())
        )
        set_first_name = AsyncMock()
        with (
            patch.object(main_menu_handlers, "update_user", new=AsyncMock()),
            patch.object(main_menu_handlers, "set_first_name", new=set_first_name),
            patch.object(
                main_menu_handlers,
                "is_onboarding_done",
                new=AsyncMock(return_value=True),
            ),
            patch.object(
                main_menu_handlers, "main_menu", new=AsyncMock(return_value=MAIN_MENU)
            ),
        ):
            result = await main_menu_handlers.get_users_class(update, context)

        self.assertEqual(result, MAIN_MENU)
        set_first_name.assert_awaited_once_with(101, "Ученик")
        self.assertEqual(context.user_data["first_name"], "Ученик")


class SubjectsScreenTests(unittest.IsolatedAsyncioTestCase):
    async def test_subjects_screen_addresses_student_by_name(self):
        update = callback_update()
        context = callback_context({"first_name": "Ученик"})
        textbooks = [{"id": 1, "subject": "Математика", "title": "Алгебра"}]

        await topic_menu._render_subjects(update, context, textbooks, [])

        text = edited_text(update)
        self.assertTrue(text.startswith("Ученик, над чем поработаем сегодня?"))

    async def test_subjects_screen_without_name_is_neutral(self):
        update = callback_update()
        context = callback_context()
        textbooks = [{"id": 1, "subject": "Математика", "title": "Алгебра"}]

        with patch.object(
            topic_menu, "get_first_name", new=AsyncMock(return_value="")
        ):
            await topic_menu._render_subjects(update, context, textbooks, [])

        text = edited_text(update)
        self.assertEqual(text, "Над чем поработаем сегодня?\nВыберите предмет:")
        self.assertNotIn("None", text)


class TopicCardTests(unittest.IsolatedAsyncioTestCase):
    async def test_topic_card_asks_by_name(self):
        update = callback_update("t:0")
        context = callback_context(
            {
                "class_user": 7,
                "first_name": "Ученик",
                "topic_list": [{"id": 11, "title": "Сила трения", "done": False}],
            }
        )

        await topic_menu.show_topic_screen(update, context, 0)

        text = edited_text(update)
        self.assertIn("Тема: Сила трения", text)
        self.assertIn("Ученик, что делаем?", text)

    async def test_topic_card_without_name_is_neutral(self):
        update = callback_update("t:0")
        context = callback_context(
            {
                "class_user": 7,
                "topic_list": [{"id": 11, "title": "Сила трения", "done": False}],
            }
        )

        with patch.object(
            topic_menu, "get_first_name", new=AsyncMock(return_value="")
        ):
            await topic_menu.show_topic_screen(update, context, 0)

        text = edited_text(update)
        self.assertEqual(text, "Тема: Сила трения\n\nЧто делаем?")
        self.assertNotIn("None", text)


class AssistantPromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_assistant_prompt_instructs_to_use_name(self):
        context = SimpleNamespace(
            user_data={"class_user": 7},
            bot=SimpleNamespace(
                edit_message_text=AsyncMock(), send_message=AsyncMock()
            ),
        )
        ask = AsyncMock(return_value="Ответ")
        with (
            patch.object(gpt_handlers, "get_first_name", new=AsyncMock(return_value="Ученик")),
            patch.object(gpt_handlers.llm, "ask", new=ask),
        ):
            await gpt_handlers.generate_and_send_answer(
                context, chat_id=2, message_id=55, m_text="Что такое сила?",
                user_id=1,
            )

        system_prompt = ask.await_args.args[0]
        self.assertIn(
            "Обращайся к ученику по имени: Ученик (не чаще одного раза в ответе).",
            system_prompt,
        )
        self.assertEqual(context.user_data["first_name"], "Ученик")

    async def test_assistant_prompt_without_name_has_no_instruction(self):
        context = SimpleNamespace(
            user_data={"class_user": 7},
            bot=SimpleNamespace(
                edit_message_text=AsyncMock(), send_message=AsyncMock()
            ),
        )
        ask = AsyncMock(return_value="Ответ")
        with (
            patch.object(gpt_handlers, "get_first_name", new=AsyncMock(return_value="")),
            patch.object(gpt_handlers.llm, "ask", new=ask),
        ):
            await gpt_handlers.generate_and_send_answer(
                context, chat_id=2, message_id=55, m_text="Что такое сила?"
            )

        self.assertNotIn("Обращайся к ученику по имени", ask.await_args.args[0])


class QuizSummaryTests(unittest.IsolatedAsyncioTestCase):
    def quiz_update(self):
        return callback_update("v:4:0.")

    def quiz_context(self, first_name):
        questions = [
            {
                "question": f"Вопрос {number}",
                "answers": ["А", "Б", "В", "Г"],
                "correct_answer": "А",
            }
            for number in range(5)
        ]
        return SimpleNamespace(
            user_data={
                "question_list": questions,
                "num_quest": 4,
                "win": 3,
                "wrong_answers": [],
                "first_name": first_name,
            },
            bot=SimpleNamespace(
                send_message=AsyncMock(), delete_message=AsyncMock()
            ),
        )

    async def test_quiz_summary_addresses_student_by_name(self):
        update = self.quiz_update()
        context = self.quiz_context("Ученик")

        await victorina_handlers.get_ansver(update, context)

        self.assertEqual(
            edited_text(update),
            "Ученик, 4 из 5 — твоя оценка: 4.0",
        )

    async def test_quiz_summary_without_name_is_neutral(self):
        update = self.quiz_update()
        context = self.quiz_context("")

        with patch.object(
            victorina_handlers, "get_first_name", new=AsyncMock(return_value="")
        ):
            await victorina_handlers.get_ansver(update, context)

        text = edited_text(update)
        self.assertEqual(text, "Правильных ответов: 4 из 5. Твоя оценка: 4.0")
        self.assertNotIn("None", text)


if __name__ == "__main__":
    unittest.main()
