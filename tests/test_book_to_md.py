"""Офлайн-проверки конвертера PDF в Markdown."""

import asyncio
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
import pymupdf

from services import book_to_md
from services.book_to_md import find_section


class FindSectionTests(unittest.TestCase):
    def write_md(self, directory: str, text: str) -> Path:
        path = Path(directory) / "book.md"
        path.write_text(text, encoding="utf-8")
        return path

    def test_returns_text_from_heading_to_next_page(self):
        """Раздел начинается со строки заголовка и заканчивается перед новой страницей."""
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_md(
                directory,
                "## Страница 1\n\n"
                "ГЛАВА. Строение вещества\n"
                "Молекулы находятся в непрерывном движении.\n\n"
                "## Страница 2\n\nТекст следующей страницы.\n",
            )
            section = find_section(path, "Строение вещества")

        self.assertEqual(
            section,
            "ГЛАВА. Строение вещества\n"
            "Молекулы находятся в непрерывном движении.",
        )

    def test_search_ignores_case_and_yo(self):
        """Регистр букв и различие между ё и е не влияют на поиск."""
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_md(
                directory,
                "## Страница 1\n\nВСЁ О ВЕЩЕСТВАХ\nМолекулы и атомы.\n",
            )
            section = find_section(path, "все о веществах")

        self.assertEqual(section, "ВСЁ О ВЕЩЕСТВАХ\nМолекулы и атомы.")

    def test_result_is_limited_by_max_chars(self):
        """Результат обрезается ровно по заданному числу символов."""
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_md(
                directory,
                "## Страница 1\n\nСтроение вещества\nМолекулы и атомы.\n",
            )
            section = find_section(path, "Строение вещества", max_chars=20)

        self.assertEqual(section, "Строение вещества\nМо")
        self.assertEqual(len(section), 20)

    def test_repeated_heading_uses_most_informative_fragment(self):
        """При повторных колонтитулах выбирается наиболее содержательный фрагмент."""
        with tempfile.TemporaryDirectory() as directory:
            path = self.write_md(
                directory,
                "## Страница 1\n\nСтроение вещества\nКороткий аванзаголовок.\n\n"
                "## Страница 2\n\nСтроение вещества\n"
                + "Молекулы находятся в непрерывном движении. " * 5
                + "\n\n## Страница 3\n\nСледующая страница.\n",
            )
            section = find_section(path, "Строение вещества")

        self.assertIn("Молекулы находятся", section)
        self.assertNotIn("Короткий аванзаголовок", section)
        self.assertNotIn("Следующая страница", section)


class ConvertTests(unittest.TestCase):
    def test_text_layer_is_used_without_ocr(self):
        """Страница с достаточным текстовым слоем не отправляется в OCR."""
        source_text = "Molecules move continuously in solids, liquids and gases. " * 3
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "text.pdf"
            document = pymupdf.open()
            page = document.new_page()
            page.insert_textbox(
                pymupdf.Rect(50, 50, 550, 250), source_text, fontsize=12
            )
            document.save(pdf_path)
            document.close()

            with patch.object(
                book_to_md,
                "_ocr_page",
                create=True,
                side_effect=AssertionError("OCR не должен вызываться"),
            ):
                result = asyncio.run(
                    book_to_md.convert(pdf_path, Path(directory) / "out")
                )

            markdown = Path(result["md_path"]).read_text(encoding="utf-8")

        self.assertEqual(result["pages"], 1)
        self.assertEqual(result["ocr_pages"], 0)
        self.assertEqual(result["failed_pages"], 0)
        self.assertEqual(result["images"], 0)
        self.assertFalse(result["truncated"])
        self.assertEqual(result["ocr_skipped_pages"], 0)
        self.assertGreater(result["chars"], 50)
        self.assertIn("## Страница 1", markdown)
        self.assertIn("Molecules move continuously", markdown)
        self.assertNotIn("[страница не распознана]", markdown)

    def test_ocr_failure_marks_page_and_keeps_partial_result(self):
        """Сбой OCR помечает только свою страницу и не отменяет создание MD."""
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "scan.pdf"
            document = pymupdf.open()
            document.new_page()
            document.save(pdf_path)
            document.close()

            with patch.object(
                book_to_md,
                "_ocr_page",
                create=True,
                side_effect=OSError("Tesseract недоступен"),
            ) as ocr_mock:
                result = asyncio.run(
                    book_to_md.convert(pdf_path, Path(directory) / "out")
                )
            markdown = Path(result["md_path"]).read_text(encoding="utf-8")

        self.assertEqual(ocr_mock.call_count, 1)
        self.assertEqual(result["pages"], 1)
        self.assertEqual(result["ocr_pages"], 1)
        self.assertEqual(result["failed_pages"], 1)
        self.assertEqual(result["chars"], 0)
        self.assertIn("## Страница 1", markdown)
        self.assertIn("[страница не распознана]", markdown)

    def test_page_images_are_saved_and_linked(self):
        """Изображения извлекаются в img и добавляются после текста страницы."""
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "illustrated.pdf"
            image_buffer = io.BytesIO()
            Image.new("RGB", (3, 2), "red").save(image_buffer, format="PNG")
            document = pymupdf.open()
            page = document.new_page()
            page.insert_textbox(
                pymupdf.Rect(50, 50, 550, 200),
                "Molecules move continuously in solids, liquids and gases. " * 3,
                fontsize=12,
            )
            page.insert_image(
                pymupdf.Rect(50, 220, 53, 222), stream=image_buffer.getvalue()
            )
            document.save(pdf_path)
            document.close()

            result = asyncio.run(
                book_to_md.convert(pdf_path, Path(directory) / "out")
            )
            markdown = Path(result["md_path"]).read_text(encoding="utf-8")
            image_path = Path(result["md_path"]).parent / "img" / "page_1_1.png"
            image_exists = image_path.is_file()
            image_size = image_path.stat().st_size if image_exists else 0

        self.assertEqual(result["images"], 1)
        self.assertEqual(result["ocr_pages"], 0)
        self.assertIn("![рис. 1.1](img/page_1_1.png)", markdown)
        self.assertTrue(image_exists)
        self.assertGreater(image_size, 0)

    def test_document_over_400_pages_is_rejected(self):
        """Слишком большой документ отклоняется до запуска OCR."""
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "large.pdf"
            document = pymupdf.open()
            for _ in range(401):
                document.new_page()
            document.save(pdf_path)
            document.close()

            with (
                patch.object(
                    book_to_md,
                    "_ocr_page",
                    create=True,
                    return_value="Распознанный текст",
                ) as ocr_mock,
                self.assertRaises(ValueError),
            ):
                asyncio.run(book_to_md.convert(pdf_path, Path(directory) / "out"))

        self.assertEqual(ocr_mock.call_count, 0)


class _FakeClock:
    """Управляемые часы: время идёт только тогда, когда его двигает OCR."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now


class ConvertBudgetTests(unittest.TestCase):
    def make_empty_pdf(self, directory: str, pages: int) -> Path:
        pdf_path = Path(directory) / "scan.pdf"
        document = pymupdf.open()
        for _ in range(pages):
            document.new_page()
        document.save(pdf_path)
        document.close()
        return pdf_path

    def test_budget_exhaustion_marks_remaining_pages(self):
        """По исчерпании 5 секунд оставшиеся страницы получают пометку."""
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = self.make_empty_pdf(directory, 3)
            clock = _FakeClock()

            def fake_ocr(page, timeout_sec=60):
                clock.now += 3.0
                return "Распознанный текст"

            with (
                patch.object(book_to_md, "time", clock),
                patch.object(
                    book_to_md, "_ocr_page", side_effect=fake_ocr
                ) as ocr_mock,
            ):
                result = asyncio.run(
                    book_to_md.convert(
                        pdf_path, Path(directory) / "out", budget_sec=5
                    )
                )
            markdown = Path(result["md_path"]).read_text(encoding="utf-8")

        self.assertTrue(result["truncated"])
        self.assertEqual(result["pages"], 3)
        self.assertEqual(result["ocr_pages"], 2)
        self.assertEqual(ocr_mock.call_count, 2)
        self.assertEqual(result["failed_pages"], 1)
        self.assertIn("## Страница 3", markdown)
        self.assertIn("[страница не распознана: лимит времени]", markdown)
        self.assertEqual(ocr_mock.call_args_list[0].kwargs["timeout_sec"], 5)
        self.assertEqual(ocr_mock.call_args_list[1].kwargs["timeout_sec"], 2)
        self.assertEqual(result["elapsed_sec"], 6.0)

    def test_ocr_stops_at_max_pages_per_call(self):
        """При 12 страницах без текста OCR запускается ровно 8 раз."""
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = self.make_empty_pdf(directory, 12)
            with patch.object(
                book_to_md, "_ocr_page", return_value="Распознанный текст"
            ) as ocr_mock:
                result = asyncio.run(
                    book_to_md.convert(pdf_path, Path(directory) / "out")
                )
            markdown = Path(result["md_path"]).read_text(encoding="utf-8")

        self.assertEqual(book_to_md.MAX_OCR_PAGES, 8)
        self.assertEqual(ocr_mock.call_count, 8)
        self.assertEqual(result["pages"], 12)
        self.assertEqual(result["ocr_pages"], 8)
        self.assertEqual(result["ocr_skipped_pages"], 4)
        self.assertEqual(result["failed_pages"], 4)
        self.assertTrue(result["truncated"])
        self.assertEqual(
            markdown.count("[страница не распознана: лимит OCR]"), 4
        )

    def test_text_layer_survives_budget_exhaustion(self):
        """Страницы с текстом сохраняются, даже когда бюджет уже исчерпан."""
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "text.pdf"
            document = pymupdf.open()
            for number in range(3):
                page = document.new_page()
                page.insert_textbox(
                    pymupdf.Rect(50, 50, 550, 250),
                    f"Страница {number}. "
                    + "Molecules move continuously in solids. " * 5,
                    fontsize=12,
                )
            document.save(pdf_path)
            document.close()

            with patch.object(
                book_to_md,
                "_ocr_page",
                side_effect=AssertionError("OCR не должен вызываться"),
            ):
                result = asyncio.run(
                    book_to_md.convert(
                        pdf_path, Path(directory) / "out", budget_sec=0
                    )
                )
            markdown = Path(result["md_path"]).read_text(encoding="utf-8")

        self.assertTrue(result["truncated"])
        self.assertEqual(result["ocr_pages"], 0)
        self.assertEqual(result["failed_pages"], 0)
        self.assertGreater(result["chars"], 0)
        self.assertIn("Molecules move continuously", markdown)
        self.assertEqual(
            markdown.count("[страница не распознана: лимит времени]"), 3
        )


class OcrTests(unittest.TestCase):
    def test_ocr_prepares_image_and_calls_russian_tesseract(self):
        """OCR использует grayscale x2, русский словарь и тайм-аут 60 секунд."""
        document = pymupdf.open()
        page = document.new_page(width=72, height=72)
        observed = {}

        def fake_run(command, **kwargs):
            with Image.open(command[1]) as image:
                observed["mode"] = image.mode
                observed["size"] = image.size
            observed["command"] = command
            observed["kwargs"] = kwargs
            return subprocess.CompletedProcess(
                command, 0, stdout="Молекулы движутся.\n", stderr=""
            )

        with tempfile.TemporaryDirectory() as directory:
            tessdata = str(Path(directory) / "tessdata")
            with (
                patch.dict(os.environ, {"TESSDATA_PREFIX": tessdata}),
                patch("subprocess.run", side_effect=fake_run),
            ):
                text = book_to_md._ocr_page(page)

        document.close()
        self.assertEqual(text, "Молекулы движутся.")
        self.assertEqual(observed["mode"], "L")
        self.assertEqual(observed["size"], (400, 400))
        self.assertEqual(observed["command"][-4:], ["--psm", "4", "-l", "rus"])
        self.assertEqual(observed["kwargs"]["timeout"], 60)
        self.assertEqual(observed["kwargs"]["env"]["TESSDATA_PREFIX"], tessdata)


if __name__ == "__main__":
    unittest.main()
