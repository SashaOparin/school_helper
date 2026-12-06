"""Проверка PDF до сохранения: структура, опасные элементы и тайм-аут."""

import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pymupdf

from config.states import BOOK_PDF
from handlers import book_upload
from services import file_guard


def make_pdf(pages: int = 1, text: str = "Текст учебника") -> bytes:
    """Обычный PDF с текстовым слоем на каждой странице."""
    document = pymupdf.open()
    for index in range(pages):
        page = document.new_page()
        if text:
            page.insert_text((72, 72), f"{text} {index + 1}")
    data = document.tobytes()
    document.close()
    return data


def make_action_pdf(action: str) -> bytes:
    """PDF, у которого OpenAction — заданное действие."""
    document = pymupdf.open()
    document.new_page()
    xref = document.get_new_xref()
    document.update_object(xref, action)
    document.xref_set_key(
        document.pdf_catalog(), "OpenAction", f"{xref} 0 R"
    )
    data = document.tobytes()
    document.close()
    return data


def make_javascript_pdf() -> bytes:
    return make_action_pdf("<< /S /JavaScript /JS (app.alert\\('x'\\);) >>")


def make_launch_pdf() -> bytes:
    return make_action_pdf("<< /S /Launch /F (notepad.exe) >>")


def make_embedded_pdf() -> bytes:
    document = pymupdf.open()
    document.new_page()
    document.embfile_add("note.txt", b"hello")
    data = document.tobytes()
    document.close()
    return data


def make_encrypted_pdf() -> bytes:
    document = pymupdf.open()
    document.new_page()
    data = document.tobytes(
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        owner_pw="owner",
        user_pw="user",
    )
    document.close()
    return data


def make_zero_page_pdf() -> bytes:
    """PDF с пустым деревом страниц: pymupdf сам такой файл не сохраняет."""
    return (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"
        b"trailer\n<< /Root 1 0 R /Size 3 >>\n%%EOF\n"
    )


def document_update(pdf_bytes: bytes, filename: str = "book.pdf"):
    document = SimpleNamespace(
        file_name=filename,
        file_size=len(pdf_bytes),
        get_file=AsyncMock(
            return_value=SimpleNamespace(
                download_as_bytearray=AsyncMock(return_value=pdf_bytes)
            )
        ),
    )
    return SimpleNamespace(
        callback_query=None,
        effective_message=SimpleNamespace(document=document),
        effective_user=SimpleNamespace(id=10),
        effective_chat=SimpleNamespace(id=20),
    )


def upload_context():
    return SimpleNamespace(
        user_data={},
        bot=SimpleNamespace(send_message=AsyncMock()),
        application=None,
    )


def button_labels(markup) -> list[str]:
    return [button.text for row in markup.inline_keyboard for button in row]


class ValidPdfTests(unittest.TestCase):
    def test_usual_textbook_pdf_is_accepted(self):
        """Обычный PDF: ok, одна страница, флагов опасности нет."""
        verdict = file_guard.validate_pdf_bytes(make_pdf())

        self.assertTrue(verdict["ok"], verdict["reason"])
        self.assertEqual(verdict["reason"], "")
        self.assertEqual(verdict["pages"], 1)
        self.assertFalse(verdict["encrypted"])
        self.assertFalse(verdict["has_js"])
        self.assertFalse(verdict["has_launch"])
        self.assertFalse(verdict["has_embedded"])

    def test_pdf_at_page_limit_is_accepted(self):
        """Ровно 400 страниц — ещё допустимо."""
        verdict = file_guard.validate_pdf_bytes(make_pdf(pages=400))

        self.assertTrue(verdict["ok"], verdict["reason"])
        self.assertEqual(verdict["pages"], 400)


class RejectedPdfTests(unittest.TestCase):
    def test_text_file_named_pdf_is_rejected(self):
        """Текст с расширением .pdf: нет сигнатуры."""
        verdict = file_guard.validate_pdf_bytes(
            b"<!DOCTYPE html><html><body>not a pdf</body></html>"
        )

        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["reason"], file_guard.REASON_NOT_PDF)

    def test_pdf_with_javascript_is_rejected(self):
        """/JavaScript в OpenAction: отказ с понятной причиной."""
        verdict = file_guard.validate_pdf_bytes(make_javascript_pdf())

        self.assertFalse(verdict["ok"])
        self.assertTrue(verdict["has_js"])
        self.assertEqual(verdict["reason"], file_guard.REASON_SCRIPTS)
        self.assertNotIn("javascript", verdict["reason"].lower())

    def test_pdf_with_launch_action_is_rejected(self):
        """Автозапуск программы: отказ."""
        verdict = file_guard.validate_pdf_bytes(make_launch_pdf())

        self.assertFalse(verdict["ok"])
        self.assertTrue(verdict["has_launch"])
        self.assertEqual(verdict["reason"], file_guard.REASON_LAUNCH)

    def test_pdf_with_embedded_file_is_rejected(self):
        """Вложенный файл: отказ."""
        verdict = file_guard.validate_pdf_bytes(make_embedded_pdf())

        self.assertFalse(verdict["ok"])
        self.assertTrue(verdict["has_embedded"])
        self.assertEqual(verdict["reason"], file_guard.REASON_ATTACHMENTS)

    def test_zero_page_pdf_is_rejected(self):
        """0 страниц: отказ."""
        verdict = file_guard.validate_pdf_bytes(make_zero_page_pdf())

        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["pages"], 0)
        self.assertEqual(verdict["reason"], file_guard.REASON_NO_PAGES)

    def test_401_pages_is_rejected(self):
        """401 страница: отказ."""
        verdict = file_guard.validate_pdf_bytes(make_pdf(pages=401))

        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["pages"], 401)
        self.assertEqual(verdict["reason"], file_guard.REASON_TOO_MANY_PAGES)

    def test_file_over_20mb_is_rejected(self):
        """Больше 20 МБ (заглушка): отказ без разбора."""
        payload = b"%PDF-" + b"0" * (file_guard.MAX_PDF_BYTES + 1)

        verdict = file_guard.validate_pdf_bytes(payload)

        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["reason"], file_guard.REASON_TOO_BIG)

    def test_encrypted_pdf_is_rejected(self):
        """PDF под паролем: отказ."""
        verdict = file_guard.validate_pdf_bytes(make_encrypted_pdf())

        self.assertFalse(verdict["ok"])
        self.assertTrue(verdict["encrypted"])
        self.assertEqual(verdict["reason"], file_guard.REASON_PASSWORD)

    def test_empty_payload_is_rejected(self):
        """Пустые байты: отказ."""
        verdict = file_guard.validate_pdf_bytes(b"")

        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["reason"], file_guard.REASON_EMPTY)

    def test_reasons_are_human_readable(self):
        """Причины отказа — обычные слова, без пугающих терминов."""
        reasons = [
            file_guard.REASON_EMPTY,
            file_guard.REASON_TOO_BIG,
            file_guard.REASON_NOT_PDF,
            file_guard.REASON_BROKEN,
            file_guard.REASON_PASSWORD,
            file_guard.REASON_NO_PAGES,
            file_guard.REASON_TOO_MANY_PAGES,
            file_guard.REASON_SCRIPTS,
            file_guard.REASON_LAUNCH,
            file_guard.REASON_ATTACHMENTS,
            file_guard.UNCHECKED_REASON,
        ]
        for reason in reasons:
            self.assertTrue(reason.strip())
            lowered = reason.lower()
            for scary in ("javascript", "эксплойт", "вредонос", "атака", "вирус"):
                self.assertNotIn(scary, lowered)


class SafeAnalyzeTests(unittest.TestCase):
    def test_valid_file_on_disk_is_accepted(self):
        """Файл на диске: анализ в отдельном процессе возвращает ok."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "book.pdf"
            path.write_bytes(make_pdf(pages=2))

            verdict = file_guard.safe_analyze(path)

        self.assertTrue(verdict["ok"], verdict["reason"])
        self.assertEqual(verdict["pages"], 2)

    def test_text_file_with_pdf_extension_is_rejected_on_disk(self):
        """Текст, сохранённый как .pdf, отклоняется и через safe_analyze."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fake.pdf"
            path.write_text("это обычный текст, а не документ", encoding="utf-8")

            verdict = file_guard.safe_analyze(path)

        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["reason"], file_guard.REASON_NOT_PDF)

    def test_missing_file_returns_unchecked(self):
        """Нет файла: отказ без исключения."""
        with tempfile.TemporaryDirectory() as directory:
            verdict = file_guard.safe_analyze(Path(directory) / "nope.pdf")

        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["reason"], file_guard.UNCHECKED_REASON)

    def test_timeout_does_not_hang_and_returns_unchecked(self):
        """Тайм-аут анализа: ok=False, причина про проверку, без зависания."""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "book.pdf"
            path.write_bytes(make_pdf())

            started = time.monotonic()
            # Процесс заведомо не успевает стартовать: проверяем сам тайм-аут.
            verdict = file_guard.safe_analyze(path, timeout=0.001)
            elapsed = time.monotonic() - started

        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["reason"], file_guard.UNCHECKED_REASON)
        self.assertLess(elapsed, 10)


class HandlerGuardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.save_calls: list[tuple] = []

        async def counting_save(*args, **kwargs):
            self.save_calls.append(args)
            return {
                "path": str(Path(tempfile.gettempdir()) / "absent.pdf"),
                "pages": 1,
                "text_pages": 1,
            }

        self.save_patch = patch.object(
            book_upload, "save_pdf", new=counting_save
        )
        self.save_patch.start()
        self.convert = AsyncMock(return_value={"chars": 10, "md_path": "x.md"})
        self.convert_patch = patch.object(
            book_upload, "_convert_textbook", new=self.convert
        )
        self.convert_patch.start()
        self.admin_patch = patch.dict(os.environ, {"ADMIN_IDS": "10"})
        self.admin_patch.start()

    async def asyncTearDown(self):
        self.convert_patch.stop()
        self.admin_patch.stop()
        self.save_patch.stop()

    async def _reject(self, payload: bytes, filename: str = "book.pdf"):
        update = document_update(payload, filename=filename)
        context = upload_context()

        result = await book_upload.handle_book_document(update, context)

        kwargs = context.bot.send_message.await_args.kwargs
        return result, kwargs

    async def test_text_file_is_rejected_without_saving(self):
        """Не-PDF: отказ, save_pdf не вызван, есть кнопки «Назад»/«В меню»."""
        result, kwargs = await self._reject(b"just a text file", "book.pdf")

        self.assertEqual(result, BOOK_PDF)
        self.assertEqual(self.save_calls, [])
        self.convert.assert_not_awaited()
        self.assertTrue(
            kwargs["text"].startswith(
                "Файл не похож на обычный учебник PDF: "
            )
        )
        self.assertIn("это не PDF-файл", kwargs["text"])
        self.assertTrue(kwargs["text"].endswith(". Пришлите другой файл."))
        self.assertEqual(
            button_labels(kwargs["reply_markup"]), ["Назад", "В меню"]
        )

    async def test_pdf_with_javascript_is_rejected_without_saving(self):
        """PDF со скриптом: отказ до save_pdf и конвертации."""
        result, kwargs = await self._reject(make_javascript_pdf())

        self.assertEqual(result, BOOK_PDF)
        self.assertEqual(self.save_calls, [])
        self.convert.assert_not_awaited()
        self.assertIn("встроенные программы", kwargs["text"])

    async def test_broken_pdf_is_rejected_without_saving(self):
        """Битый PDF с сигнатурой: отказ, сохранения нет."""
        result, kwargs = await self._reject(b"%PDF-1.7 broken structure")

        self.assertEqual(result, BOOK_PDF)
        self.assertEqual(self.save_calls, [])
        self.assertIn("не похож на обычный учебник", kwargs["text"])

    async def test_rejection_log_has_no_filename_or_content(self):
        """В логе отказа — только причина и размер, без имени и содержимого."""
        update = document_update(
            b"private-payload-12345", filename="vasya_secret_book.pdf"
        )
        context = upload_context()

        with self.assertLogs("handlers.book_upload", level="WARNING") as captured:
            await book_upload.handle_book_document(update, context)

        logged = "\n".join(captured.output)
        self.assertIn("размер", logged)
        self.assertNotIn("vasya_secret_book", logged)
        self.assertNotIn("private-payload", logged)

    async def test_usual_pdf_reaches_save_pdf(self):
        """Обычный PDF проходит проверку и сохраняется как раньше."""
        update = document_update(make_pdf())
        context = upload_context()

        result = await book_upload.handle_book_document(update, context)

        self.assertEqual(result, BOOK_PDF)
        self.assertEqual(len(self.save_calls), 1)
        text = context.bot.send_message.await_args.kwargs["text"]
        self.assertIn("Учебник сохранён", text)


if __name__ == "__main__":
    unittest.main()
