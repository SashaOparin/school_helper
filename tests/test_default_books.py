"""Учебники по умолчанию: выдача всем классам и экран без загрузки для ученика."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite

from config.states import MAIN_MENU
from db import database, programs_crud, textbook_crud, users_crud
from handlers import topic_menu
from services import default_textbooks


class DefaultBooksTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / "default.db")
        self.patches = [
            patch.object(database, "DB_PATH", self.db_path, create=True),
            patch.object(programs_crud, "DB_PATH", self.db_path, create=True),
            patch.object(users_crud, "DB_PATH", self.db_path),
            patch.object(textbook_crud, "DB_PATH", self.db_path),
        ]
        for item in self.patches:
            item.start()
        await database.create_tables(None)

    async def asyncTearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp_dir.cleanup()

    async def publish_default(self, subject="Физика", filename="book.pdf"):
        book_path = Path(self.temp_dir.name) / filename
        book_path.write_bytes(b"%PDF-1.4 test")
        book_id = await textbook_crud.add_textbook(
            0,
            {
                "subject": subject,
                "title": f"{subject}. 7 класс",
                "author": "Автор",
                "local_path": str(book_path),
                "status": textbook_crud.STATUS_READY,
            },
        )
        await textbook_crud.add_topics(book_id, ["§ 1. Первая тема", "§ 2. Вторая тема"])
        program_id = await programs_crud.create_program(
            name=f"{subject} · 7 класс",
            grade=7,
            source=default_textbooks.PROGRAM_SOURCE,
        )
        await programs_crud.assign_textbook_to_program(program_id, book_id)
        await programs_crud.set_program_status(program_id, "active")
        return book_id

    async def add_user(self, tg_id=555, class_=5):
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT INTO users (id_tg, class) VALUES (?, ?)", (tg_id, class_)
            )
            await db.commit()


class GiveDefaultBooksTests(DefaultBooksTestCase):
    async def test_book_is_given_to_user_of_another_class(self):
        await self.publish_default("Физика")
        await self.add_user(tg_id=555, class_=5)

        await default_textbooks.give_default_books(555)

        books = await textbook_crud.get_textbooks(555)
        self.assertEqual(len(books), 1)
        self.assertEqual(books[0]["subject"], "Физика")
        topics = await textbook_crud.get_topics(books[0]["id"])
        self.assertEqual(len(topics), 2)

    async def test_repeated_call_does_not_duplicate(self):
        await self.publish_default("Физика")
        await self.add_user(tg_id=555, class_=7)

        await default_textbooks.give_default_books(555)
        await default_textbooks.give_default_books(555)

        books = await textbook_crud.get_textbooks(555)
        self.assertEqual(len(books), 1)

    async def test_personal_book_blocks_default_for_same_subject(self):
        await self.publish_default("Физика")
        await self.add_user(tg_id=555, class_=7)
        personal_path = Path(self.temp_dir.name) / "personal.pdf"
        personal_path.write_bytes(b"%PDF-1.4 personal")
        await textbook_crud.add_textbook(
            555,
            {
                "subject": "Физика",
                "title": "Мой учебник",
                "local_path": str(personal_path),
                "status": textbook_crud.STATUS_READY,
            },
        )

        await default_textbooks.give_default_books(555)

        books = await textbook_crud.get_textbooks(555)
        self.assertEqual(len(books), 1)
        self.assertEqual(books[0]["title"], "Мой учебник")


def callback_update(user_id=555):
    query = SimpleNamespace(
        data="subj_open",
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    return SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=20),
    )


def callback_context():
    return SimpleNamespace(
        user_data={},
        bot=SimpleNamespace(send_message=AsyncMock()),
    )


def screen_buttons(update):
    kwargs = update.callback_query.edit_message_text.await_args.kwargs
    return [button for row in kwargs["reply_markup"].inline_keyboard for button in row]


class EmptyBooksScreenTests(DefaultBooksTestCase):
    async def open_without_books(self, is_admin):
        update = callback_update()
        context = callback_context()
        with (
            patch.object(topic_menu, "is_admin", return_value=is_admin),
            patch.object(topic_menu, "_ensure_class", new=AsyncMock()),
            patch.object(topic_menu, "_user_textbooks", new=AsyncMock(return_value=[])),
        ):
            state = await topic_menu.open_topics(update, context)
        return update, state

    async def test_student_has_no_upload_button(self):
        update, state = await self.open_without_books(is_admin=False)
        self.assertEqual(state, MAIN_MENU)
        self.assertEqual([b.callback_data for b in screen_buttons(update)], ["main_menu"])
        text = update.callback_query.edit_message_text.await_args.args[0]
        self.assertIn("администратор", text)

    async def test_admin_still_has_upload_button(self):
        update, _ = await self.open_without_books(is_admin=True)
        self.assertEqual(
            [b.callback_data for b in screen_buttons(update)],
            ["book_start", "main_menu"],
        )


if __name__ == "__main__":
    unittest.main()
