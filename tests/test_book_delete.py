"""Проверки статуса распознавания, списка «Мои учебники» и удаления PDF."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite
import pymupdf

from config.states import BOOK_PDF
from db import textbook_crud
from handlers import book_upload
from services import book_store


def make_pdf(text: str = "") -> bytes:
    """PDF с текстовым слоем или полностью пустая страница."""
    document = pymupdf.open()
    page = document.new_page()
    if text:
        page.insert_text((72, 72), text)
    data = document.tobytes()
    document.close()
    return data


def callback_update(data: str, user_id: int = 10, chat_id: int = 20):
    query = SimpleNamespace(
        data=data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    return SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=chat_id),
        effective_message=None,
    )


def callback_context():
    return SimpleNamespace(
        user_data={},
        bot=SimpleNamespace(send_message=AsyncMock()),
        application=None,
    )


def document_update(pdf_bytes: bytes, filename: str = "scan.pdf", user_id: int = 10):
    document = SimpleNamespace(
        file_name=filename,
        get_file=AsyncMock(
            return_value=SimpleNamespace(
                download_as_bytearray=AsyncMock(return_value=pdf_bytes)
            )
        ),
    )
    return SimpleNamespace(
        callback_query=None,
        effective_message=SimpleNamespace(document=document),
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=20),
    )


class BookDeleteTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.db_path = str(root / "books.db")
        self.storage = root / "storage"
        self.storage.mkdir()
        self.patches = [
            patch.object(textbook_crud, "DB_PATH", self.db_path),
            patch.object(book_store, "storage_root", return_value=self.storage),
            patch.dict(os.environ, {"ADMIN_IDS": "10"}),
        ]
        for item in self.patches:
            item.start()
        await textbook_crud.ensure_tables()

    async def asyncTearDown(self):
        for item in self.patches:
            item.stop()
        self.temp_dir.cleanup()

    async def create_book(self, user_id=10, count=5, local_path=""):
        textbook_id = await textbook_crud.add_textbook(
            user_id,
            {
                "subject": "Математика",
                "title": "Алгебра",
                "local_path": local_path,
            },
        )
        if count:
            await textbook_crud.add_topics(
                textbook_id, [f"Тема {number}" for number in range(1, count + 1)]
            )
        return textbook_id

    async def counts(self):
        async with aiosqlite.connect(self.db_path) as db:
            result = []
            for table in ("textbooks", "topics", "topic_progress"):
                cursor = await db.execute(f"SELECT COUNT(*) FROM {table}")
                result.append((await cursor.fetchone())[0])
        return tuple(result)

    def make_book_file(self, name: str = "book.pdf", payload: bytes = b"%PDF-1.4\n") -> Path:
        directory = self.storage / "10"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        path.write_bytes(payload)
        return path


class TextbookCascadeTests(BookDeleteTestCase):
    async def test_delete_textbook_removes_book_topics_and_progress(self):
        """Удаление учебника чистит textbooks, topics и topic_progress."""
        textbook_id = await self.create_book()
        topics = await textbook_crud.get_topics(textbook_id)
        await textbook_crud.set_topic_status(10, topics[0]["id"], True)
        await textbook_crud.set_topic_status(10, topics[2]["id"], False)
        self.assertEqual(await self.counts(), (1, 5, 2))

        deleted = await textbook_crud.delete_textbook(10, textbook_id)

        self.assertTrue(deleted)
        self.assertEqual(await self.counts(), (0, 0, 0))
        self.assertIsNone(await textbook_crud.get_textbook(10, textbook_id))

    async def test_delete_textbook_rejects_foreign_user(self):
        """Чужой user_id получает False, данные учебника не меняются."""
        textbook_id = await self.create_book()
        topics = await textbook_crud.get_topics(textbook_id)
        await textbook_crud.set_topic_status(10, topics[1]["id"], True)

        deleted = await textbook_crud.delete_textbook(99, textbook_id)

        self.assertFalse(deleted)
        self.assertEqual(await self.counts(), (1, 5, 1))
        self.assertIsNotNone(await textbook_crud.get_textbook(10, textbook_id))
        self.assertEqual(len(await textbook_crud.get_topics(textbook_id)), 5)

    async def test_delete_textbook_missing_returns_false(self):
        """Несуществующий учебник не вызывает исключения."""
        self.assertFalse(await textbook_crud.delete_textbook(10, 999))

    async def test_set_status_validates_and_updates(self):
        """Статус по умолчанию ready; допустимые статусы сохраняются."""
        textbook_id = await self.create_book(count=0)
        book = await textbook_crud.get_textbook(10, textbook_id)
        self.assertEqual(book["status"], "ready")

        self.assertTrue(
            await textbook_crud.set_status(
                textbook_id, textbook_crud.STATUS_PROCESSING
            )
        )
        book = await textbook_crud.get_textbook(10, textbook_id)
        self.assertEqual(book["status"], "processing")

        with self.assertRaises(ValueError):
            await textbook_crud.set_status(textbook_id, "unknown")


class DeleteBookFilesTests(BookDeleteTestCase):
    async def test_delete_book_files_removes_pdf_md_and_folder(self):
        """PDF, Markdown и папка ученика удаляются вместе."""
        path = self.make_book_file()
        path.with_suffix(".md").write_text("## Страница 1", encoding="utf-8")
        (path.parent / "img").mkdir()
        (path.parent / "img" / "page_1_1.png").write_bytes(b"png")
        textbook_id = await self.create_book(local_path=str(path))

        removed = await book_store.delete_book_files(10, textbook_id)

        self.assertTrue(removed)
        self.assertFalse(path.exists())
        self.assertFalse(path.parent.exists())

    async def test_delete_book_files_missing_file_returns_false(self):
        """Отсутствующий файл — False без исключения."""
        path = self.storage / "10" / "gone.pdf"
        textbook_id = await self.create_book(local_path=str(path))

        self.assertFalse(await book_store.delete_book_files(10, textbook_id))
        self.assertFalse(await book_store.delete_book_files(10, 999))

    async def test_delete_book_files_rejects_foreign_user(self):
        """Чужой ученик не может удалить файл."""
        path = self.make_book_file()
        textbook_id = await self.create_book(local_path=str(path))

        self.assertFalse(await book_store.delete_book_files(99, textbook_id))
        self.assertTrue(path.exists())

    async def test_delete_book_files_keeps_folder_with_other_books(self):
        """Папка и картинки сохраняются, если в ней остались другие PDF."""
        first = self.make_book_file("first.pdf")
        second = self.make_book_file("second.pdf")
        (first.parent / "img").mkdir()
        image = first.parent / "img" / "page_1_1.png"
        image.write_bytes(b"png")
        textbook_id = await self.create_book(local_path=str(first))

        self.assertTrue(await book_store.delete_book_files(10, textbook_id))
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())
        self.assertTrue(image.exists())


class MyBooksScreenTests(BookDeleteTestCase):
    async def test_list_shows_subject_title_size_date_and_status(self):
        """Список содержит предмет, название, размер, дату и статус."""
        path = self.make_book_file(payload=b"%PDF-" + b"0" * 2044)
        textbook_id = await self.create_book(local_path=str(path))
        update = callback_update("book_list")

        await book_upload.show_my_books(update, callback_context())

        kwargs = update.callback_query.edit_message_text.await_args.kwargs
        self.assertIn("Математика", kwargs["text"])
        self.assertIn("Алгебра", kwargs["text"])
        self.assertIn("2,0 КБ", kwargs["text"])
        self.assertIn("текст готов", kwargs["text"])
        buttons = [
            button
            for row in kwargs["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertTrue(
            any(
                button.text.startswith("Удалить")
                and button.callback_data == f"book_del:{textbook_id}"
                for button in buttons
            )
        )

    async def test_confirm_delete_asks_yes_or_cancel(self):
        """Подтверждение содержит «Да, удалить» и «Отмена»."""
        path = self.make_book_file()
        textbook_id = await self.create_book(local_path=str(path))
        update = callback_update(f"book_del:{textbook_id}")

        await book_upload.confirm_book_delete(update, callback_context())

        kwargs = update.callback_query.edit_message_text.await_args.kwargs
        self.assertIn("Удалить учебник", kwargs["text"])
        labels = [
            button.text
            for row in kwargs["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertEqual(labels, ["Да, удалить", "Отмена"])

    async def test_delete_callback_removes_book_and_returns_list(self):
        """«Да, удалить» удаляет данные, файл и показывает пустой список."""
        path = self.make_book_file()
        textbook_id = await self.create_book(local_path=str(path))
        update = callback_update(f"book_del_yes:{textbook_id}")

        await book_upload.delete_book(update, callback_context())

        kwargs = update.callback_query.edit_message_text.await_args.kwargs
        self.assertIn("удалён", kwargs["text"])
        self.assertIn(book_upload.BOOK_LIST_EMPTY_TEXT, kwargs["text"])
        self.assertEqual(await self.counts(), (0, 0, 0))
        self.assertFalse(path.exists())

    async def test_foreign_delete_callback_keeps_book(self):
        """Не-админ не может удалить: видит отказ, данные и файл целы."""
        path = self.make_book_file()
        textbook_id = await self.create_book(local_path=str(path))
        update = callback_update(f"book_del_yes:{textbook_id}", user_id=99)

        await book_upload.delete_book(update, callback_context())

        kwargs = update.callback_query.edit_message_text.await_args.kwargs
        self.assertIn("только администрация", kwargs["text"])
        self.assertEqual(await self.counts(), (1, 5, 0))
        self.assertTrue(path.exists())

    async def test_non_admin_list_has_no_manage_buttons(self):
        """Ученику в «Мои учебники» не показываются загрузка и удаление."""
        path = self.make_book_file()
        await self.create_book(user_id=99, local_path=str(path))
        update = callback_update("book_list", user_id=99)

        await book_upload.show_my_books(update, callback_context())

        kwargs = update.callback_query.edit_message_text.await_args.kwargs
        labels = [
            button.text
            for row in kwargs["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertFalse(any(label.startswith("Удалить") for label in labels))
        self.assertNotIn("Загрузить ещё", labels)
        self.assertIn("Обновить", labels)


class UploadStatusTests(BookDeleteTestCase):
    async def test_pdf_without_text_asks_to_wait_and_recognizes_in_background(self):
        """PDF без текстового слоя: точный текст ожидания + фоновая задача."""
        update = document_update(make_pdf())
        tasks = []

        def create_task(coroutine):
            task = asyncio.create_task(coroutine)
            tasks.append(task)
            return task

        context = SimpleNamespace(
            user_data={},
            bot=SimpleNamespace(send_message=AsyncMock()),
            application=SimpleNamespace(create_task=create_task),
        )
        with patch.object(
            book_upload,
            "_convert_textbook",
            new=AsyncMock(return_value={"chars": 120, "md_path": "x.md"}),
        ):
            result = await book_upload.handle_book_document(update, context)
            self.assertEqual(result, BOOK_PDF)
            text = context.bot.send_message.await_args.kwargs["text"]
            self.assertIn(book_upload.BOOK_RECOGNIZING_TEXT, text)
            self.assertIn("Пришли фото оглавления", text)
            self.assertEqual(len(tasks), 1)
            await asyncio.gather(*tasks)

        books = await textbook_crud.get_textbooks(10)
        self.assertEqual(len(books), 1)
        self.assertEqual(books[0]["status"], "ready")
        self.assertTrue(books[0]["local_path"].endswith(".pdf"))

    async def test_pdf_with_text_marks_book_ready_without_waiting(self):
        """PDF с текстом сразу получает статус «текст готов»."""
        update = document_update(make_pdf("Text layer sample"))
        context = SimpleNamespace(
            user_data={},
            bot=SimpleNamespace(send_message=AsyncMock()),
            application=None,
        )
        with patch.object(
            book_upload,
            "_convert_textbook",
            new=AsyncMock(return_value={"chars": 50, "md_path": "x.md"}),
        ) as convert:
            await book_upload.handle_book_document(update, context)

        text = context.bot.send_message.await_args.kwargs["text"]
        self.assertIn("текст готов", text)
        self.assertEqual(convert.await_count, 1)
        books = await textbook_crud.get_textbooks(10)
        self.assertEqual(books[0]["status"], "ready")


if __name__ == "__main__":
    unittest.main()
