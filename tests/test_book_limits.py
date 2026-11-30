"""Лимит Telegram 20 МБ: экран загрузки, отказ и обычная обработка PDF."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pymupdf

from config.states import BOOK_PDF
from db import textbook_crud
from handlers import book_upload
from services import book_store


def make_pdf(text: str = "Text layer sample") -> bytes:
    document = pymupdf.open()
    page = document.new_page()
    if text:
        page.insert_text((72, 72), text)
    data = document.tobytes()
    document.close()
    return data


def callback_update(data: str = "book_start", user_id: int = 10):
    query = SimpleNamespace(
        data=data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    return SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=user_id),
        effective_chat=SimpleNamespace(id=20),
        effective_message=None,
    )


def callback_context():
    return SimpleNamespace(
        user_data={},
        bot=SimpleNamespace(send_message=AsyncMock()),
        application=None,
    )


def document_update(
    pdf_bytes: bytes,
    file_size: int | None,
    filename: str = "textbook.pdf",
    user_id: int = 10,
):
    document = SimpleNamespace(
        file_name=filename,
        file_size=file_size,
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


def button_labels(markup) -> list[str]:
    return [button.text for row in markup.inline_keyboard for button in row]


class BookLimitTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.storage = root / "storage"
        self.storage.mkdir()
        self.patches = [
            patch.object(textbook_crud, "DB_PATH", str(root / "books.db")),
            patch.object(book_store, "storage_root", return_value=self.storage),
        ]
        for item in self.patches:
            item.start()
        await textbook_crud.ensure_tables()

    async def asyncTearDown(self):
        for item in self.patches:
            item.stop()
        self.temp_dir.cleanup()


class UploadScreenLimitTests(BookLimitTestCase):
    async def test_upload_screen_states_telegram_limit_and_next_step(self):
        """Экран загрузки: 20 МБ, ограничение Telegram и фото оглавления."""
        update = callback_update()

        result = await book_upload.start_book_upload(update, callback_context())

        self.assertEqual(result, BOOK_PDF)
        text = update.callback_query.edit_message_text.await_args.kwargs["text"]
        self.assertIn("20 МБ", text)
        self.assertIn("ограничение Telegram", text)
        self.assertIn("сожмите или разбейте на части", text)
        self.assertIn("оглавления", text)


class OversizedDocumentTests(BookLimitTestCase):
    async def test_25mb_document_rejected_without_download(self):
        """25 МБ: отказ по file_size, get_file не вызывается, есть кнопки."""
        update = document_update(
            make_pdf(), file_size=25 * 1024 * 1024
        )
        context = callback_context()

        result = await book_upload.handle_book_document(update, context)

        self.assertEqual(result, BOOK_PDF)
        update.effective_message.document.get_file.assert_not_awaited()
        kwargs = context.bot.send_message.await_args.kwargs
        self.assertEqual(kwargs["text"], book_upload.BOOK_PDF_TOO_LARGE_TEXT)
        self.assertIn("20 МБ", kwargs["text"])
        self.assertIn("ограничение Telegram", kwargs["text"])
        self.assertEqual(button_labels(kwargs["reply_markup"]), ["Назад", "В меню"])

    async def test_save_pdf_size_error_shows_same_limit_text(self):
        """save_pdf бросил ValueError по размеру: тот же текст про лимит."""
        payload = b"%PDF-" + b"0" * (book_upload.TELEGRAM_FILE_LIMIT + 1)
        update = document_update(payload, file_size=None)
        context = callback_context()
        with patch.object(
            book_upload,
            "save_pdf",
            new=AsyncMock(side_effect=ValueError("PDF больше 25 МБ.")),
        ):
            await book_upload.handle_book_document(update, context)

        kwargs = context.bot.send_message.await_args.kwargs
        self.assertEqual(kwargs["text"], book_upload.BOOK_PDF_TOO_LARGE_TEXT)
        self.assertIn("20 МБ", kwargs["text"])
        self.assertEqual(button_labels(kwargs["reply_markup"]), ["Назад", "В меню"])


class NormalSizeDocumentTests(BookLimitTestCase):
    async def test_5mb_document_goes_through_usual_processing(self):
        """5 МБ: обычное скачивание, сохранение и статус «текст готов»."""
        update = document_update(make_pdf(), file_size=5 * 1024 * 1024)
        context = callback_context()

        with patch.object(
            book_upload,
            "_convert_textbook",
            new=AsyncMock(return_value={"chars": 50, "md_path": "x.md"}),
        ):
            result = await book_upload.handle_book_document(update, context)

        self.assertEqual(result, BOOK_PDF)
        update.effective_message.document.get_file.assert_awaited_once()
        text = context.bot.send_message.await_args.kwargs["text"]
        self.assertIn("Учебник сохранён", text)
        books = await textbook_crud.get_textbooks(10)
        self.assertEqual(len(books), 1)
        self.assertEqual(books[0]["status"], "ready")


if __name__ == "__main__":
    unittest.main()
