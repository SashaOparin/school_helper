"""Лимит Telegram 20 МБ: экран загрузки, отказ и обычная обработка PDF."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pymupdf

from config.states import BOOK_PDF, BOOK_PHOTOS, BOOK_TOC, SETTINGS
from db import textbook_crud
from handlers import book_upload
from services import book_store, textbook_lookup, textbook_recognition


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
            patch.dict(os.environ, {"ADMIN_IDS": "10"}),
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


def photo_update(data: bytes):
    photo = SimpleNamespace(
        file_size=len(data),
        get_file=AsyncMock(
            return_value=SimpleNamespace(download_as_bytearray=AsyncMock(return_value=data))
        ),
    )
    return SimpleNamespace(
        callback_query=None,
        effective_message=SimpleNamespace(photo=[photo]),
        effective_user=SimpleNamespace(id=10),
        effective_chat=SimpleNamespace(id=20),
    )


def pdf_with_toc() -> bytes:
    with pymupdf.open() as document:
        document.new_page().insert_text((72, 72), "Thermal motion")
        document.new_page().insert_text((72, 72), "Energy transfer")
        document.set_toc([[1, "Thermal motion", 1], [1, "Energy transfer", 2]])
        return document.tobytes()


class TextbookImportTests(BookLimitTestCase):
    async def test_pdf_indexes_bookmarks_automatically(self):
        pdf = pdf_with_toc()
        context = callback_context()
        result = await book_upload.handle_book_document(document_update(pdf, len(pdf)), context)

        self.assertEqual(result, BOOK_PDF)
        book = (await textbook_crud.get_textbooks(10))[0]
        self.assertEqual([row["title"] for row in await textbook_crud.get_topics(book["id"])],
                         ["Thermal motion", "Energy transfer"])
        self.assertIn("Оглавление готово", context.bot.send_message.await_args.kwargs["text"])

    async def test_pdf_without_toc_accepts_photo_and_repeated_photo_safely(self):
        pdf = make_pdf()
        context = callback_context()
        await book_upload.handle_book_document(document_update(pdf, len(pdf)), context)
        self.assertIn("Пришли фото оглавления", context.bot.send_message.await_args.kwargs["text"])
        topics = AsyncMock(return_value=[{"title": "Thermal motion"}, {"title": "Energy transfer"}])
        with patch.object(textbook_recognition, "recognize_toc", topics):
            for _ in range(2):
                result = await book_upload.handle_toc_photo(photo_update(b"toc image"), context)
                self.assertEqual(result, BOOK_TOC)

        book = (await textbook_crud.get_textbooks(10))[0]
        self.assertEqual([row["title"] for row in await textbook_crud.get_topics(book["id"])],
                         ["Thermal motion", "Energy transfer"])

    async def test_card_toc_upload_uses_selected_book_instead_of_previous_upload(self):
        previous_id = await textbook_crud.add_textbook(10, {"title": "Старый учебник"})
        chosen_id = await textbook_crud.add_textbook(10, {"title": "Физика 7"})
        context = callback_context()
        context.user_data["book_textbook_id"] = previous_id
        update = callback_update(f"book_toc:{chosen_id}")

        self.assertEqual(await book_upload.upload_toc_prompt(update, context), BOOK_TOC)
        self.assertIn("Физика 7", update.callback_query.edit_message_text.await_args.kwargs["text"])
        topics = AsyncMock(return_value=[{"title": "Молекулы"}])
        with patch.object(textbook_recognition, "recognize_toc", topics):
            await book_upload.handle_toc_photo(photo_update(b"toc image"), context)

        self.assertEqual(await textbook_crud.get_topics(previous_id), [])
        self.assertEqual([row["title"] for row in await textbook_crud.get_topics(chosen_id)], ["Молекулы"])

    async def test_card_toc_upload_does_not_select_another_users_book(self):
        textbook_id = await textbook_crud.add_textbook(19, {"title": "Чужой учебник"})
        context = callback_context()
        update = callback_update(f"book_toc:{textbook_id}")

        self.assertIsNone(await book_upload.upload_toc_prompt(update, context))
        self.assertNotIn("book_textbook_id", context.user_data)
        update.callback_query.edit_message_text.assert_not_awaited()

    async def test_printed_pdf_toc_page_is_sent_to_the_existing_recognizer(self):
        path = self.storage / "printed.pdf"
        with pymupdf.open() as document:
            page = document.new_page()
            font = pymupdf.Font("cjk")
            page.insert_font(fontname="toc", fontbuffer=font.buffer)
            page.insert_text((72, 72), "Оглавление", fontname="toc")
            page.insert_text((72, 100), "Thermal motion .... 3", fontname="toc")
            document.save(path)
        recognize = AsyncMock(return_value=[{"title": "Thermal motion"}])
        with patch.object(textbook_recognition, "recognize_toc", recognize):
            self.assertEqual(await textbook_recognition.read_pdf_toc(path), ["Thermal motion"])
        self.assertTrue(recognize.await_args.args[0].startswith("data:image/jpeg;base64,"))

    async def test_cover_photos_save_toc_and_continue_pdf_upload_after_restart(self):
        context = callback_context()
        meta = {"subject": "Physics", "title": "Physics Textbook", "author": "Petrov",
                "publisher": "Publisher", "year": 2020, "confidence": 1.0}
        cover = AsyncMock(return_value=meta)
        find = AsyncMock(return_value=None)
        with (
            patch.object(book_upload, "get_user", AsyncMock(return_value={"class": 7})),
            patch.object(textbook_recognition, "recognize_textbook", cover),
            patch.object(textbook_recognition, "recognize_toc", AsyncMock(return_value=[
                {"title": "Thermal motion"}, {"title": "Energy transfer"}
            ])),
            patch.object(textbook_lookup, "find_official_pdf", find),
        ):
            self.assertEqual(await book_upload.start_cover_upload(callback_update("book_cover"), context), BOOK_PHOTOS)
            for image in (b"front", b"back"):
                self.assertEqual(await book_upload.handle_cover_photo(photo_update(image), context), BOOK_PHOTOS)
            self.assertEqual(await book_upload.handle_cover_photo(photo_update(b"toc"), context), BOOK_PDF)

        cover.assert_awaited_once()
        self.assertNotEqual(cover.await_args.args[0], cover.await_args.kwargs["back_image"])
        find.assert_awaited_once()
        book = (await textbook_crud.get_textbooks(10))[0]
        self.assertEqual(book["local_path"], "")
        text, markup = await book_upload._book_list_view(10)
        self.assertIn("нужен PDF", text)
        self.assertIn(f"book_attach:{book['id']}", [
            button.callback_data for row in markup.inline_keyboard for button in row
        ])

        restarted = callback_context()
        await book_upload.attach_book_pdf(callback_update(f"book_attach:{book['id']}"), restarted)
        pdf = make_pdf()
        await book_upload.handle_book_document(document_update(pdf, len(pdf)), restarted)
        updated = await textbook_crud.get_textbooks(10)
        self.assertEqual(len(updated), 1)
        self.assertEqual(updated[0]["id"], book["id"])
        self.assertTrue(Path(updated[0]["local_path"]).is_file())
        self.assertIn("Оглавление готово", restarted.bot.send_message.await_args.kwargs["text"])

    async def test_found_pdf_goes_through_same_import_and_records_source(self):
        pdf = make_pdf()
        source = "https://cdn.rosuchebnik.ru/open/textbook.pdf"
        context = callback_context()
        context.user_data["book_cover_images"] = ["front", "back"]
        with (
            patch.object(book_upload, "get_user", AsyncMock(return_value={"class": 7})),
            patch.object(textbook_recognition, "recognize_textbook", AsyncMock(return_value={
                "subject": "Physics", "title": "Physics Textbook", "author": "Petrov"
            })),
            patch.object(textbook_recognition, "recognize_toc", AsyncMock(return_value=[
                {"title": "Thermal motion"}
            ])),
            patch.object(textbook_lookup, "find_official_pdf", AsyncMock(return_value=(pdf, source))),
        ):
            self.assertEqual(await book_upload.handle_cover_photo(photo_update(b"toc"), context), BOOK_PDF)
        book = (await textbook_crud.get_textbooks(10))[0]
        self.assertEqual(book["source_url"], source)
        self.assertTrue(book["found_online"])
        self.assertTrue(Path(book["local_path"]).is_file())


class OfficialPdfTests(unittest.IsolatedAsyncioTestCase):
    async def test_download_rejects_redirect_outside_official_sources(self):
        visited = []

        def handler(request):
            visited.append(request.url.host)
            return httpx.Response(302, headers={"Location": "https://other.example/book.pdf"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await textbook_lookup._download_pdf(client, "https://cdn.rosuchebnik.ru/book.pdf")
        self.assertIsNone(result)
        self.assertEqual(visited, ["cdn.rosuchebnik.ru"])

    async def test_edition_checks_year_and_late_content(self):
        with pymupdf.open() as document:
            for index in range(10):
                page = document.new_page()
                page.insert_text((72, 72), "Physics Textbook Petrov 2020" if index == 0 else
                                 ("Thermal motion" if index == 9 else "Chapter text"))
            data = document.tobytes()
        meta = {"title": "Physics Textbook", "author": "Petrov", "year": 2020}
        self.assertTrue(textbook_lookup._matches_edition(data, meta, ["Thermal motion"]))
        self.assertFalse(textbook_lookup._matches_edition(data, {**meta, "year": 2021}, ["Thermal motion"]))
        self.assertFalse(textbook_lookup._matches_edition(data, meta, ["Energy transfer"]))


class NonAdminUploadTests(BookLimitTestCase):
    async def test_non_admin_start_upload_is_blocked(self):
        """Обычный ученик: экран загрузки не открывается, возврат в настройки."""
        update = callback_update(user_id=11)

        with patch.dict(os.environ, {"ADMIN_IDS": "10"}):
            result = await book_upload.start_book_upload(
                update, callback_context()
            )

        self.assertEqual(result, SETTINGS)
        text = update.callback_query.edit_message_text.await_args.kwargs["text"]
        self.assertIn("только администрация", text)

    async def test_non_admin_pdf_is_rejected_without_saving(self):
        """Обычный ученик шлёт PDF: файл не сохраняется, запись не создаётся."""
        update = document_update(make_pdf(), file_size=1024, user_id=11)
        context = callback_context()

        with patch.dict(os.environ, {"ADMIN_IDS": "10"}):
            result = await book_upload.handle_book_document(update, context)

        self.assertEqual(result, SETTINGS)
        update.effective_message.document.get_file.assert_not_awaited()
        self.assertEqual(await textbook_crud.get_textbooks(11), [])


if __name__ == "__main__":
    unittest.main()
