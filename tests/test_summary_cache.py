"""Кэш пересказов и обрезка текста главы.

Пересказ главы не зависит от ученика, поэтому хранится парой
(учебник, тема). Без этого каждый из 25 учеников оплачивал одну и ту же
главу заново.
"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from db import textbook_crud
from services import summary_cache
from services.topic_context import _smart_excerpt, _truncate_by_paragraph


class TruncateByParagraphTests(unittest.TestCase):
    def test_short_text_is_unchanged(self):
        text = "Короткая глава.\n\nВторой абзац."
        self.assertEqual(_truncate_by_paragraph(text, 1000), text)

    def test_cuts_at_paragraph_boundary(self):
        first = "А" * 400
        second = "Б" * 400
        text = f"{first}\n\n{second}"
        result = _truncate_by_paragraph(text, 600)
        self.assertEqual(result, first)

    def test_never_exceeds_limit(self):
        text = "слово " * 2000
        self.assertLessEqual(len(_truncate_by_paragraph(text, 6000)), 6000)

    def test_zero_limit_keeps_text(self):
        text = "Текст"
        self.assertEqual(_truncate_by_paragraph(text, 0), text)


class SmartExcerptTests(unittest.TestCase):
    """Поведение сжатия, если его включат: начало главы и ключевые строки."""

    def test_short_text_passes_through(self):
        text = "Короткая глава."
        self.assertEqual(_smart_excerpt(text, 20000), text)

    def test_zero_limit_returns_full_text(self):
        text = "слово " * 5000
        self.assertEqual(_smart_excerpt(text, 0), text)

    def test_long_text_keeps_definitions_from_the_middle(self):
        head = "Начало главы. " + "а" * 5000
        middle = "Определение: скоростью называется путь за единицу времени."
        tail = "б" * 5000
        result = _smart_excerpt(head + "\n\n" + middle + "\n\n" + tail, 6000)
        self.assertIn("скоростью называется", result)
        self.assertIn("Ключевое из остальной главы:", result)

    def test_long_text_respects_limit(self):
        text = "слово " * 5000
        self.assertLessEqual(len(_smart_excerpt(text, 6000)), 6000)


class SummaryCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tempdir.name) / "lead.db")
        self.patch = patch.object(textbook_crud, "DB_PATH", self.db_path)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tempdir.cleanup()

    async def test_missing_summary_returns_none(self):
        self.assertIsNone(await summary_cache.get_summary(1, "§ 1. Тема"))

    async def test_saved_summary_is_returned(self):
        await summary_cache.put_summary(1, "§ 1. Тема", "1. Первое.\n2. Второе.")
        self.assertEqual(
            await summary_cache.get_summary(1, "§ 1. Тема"), "1. Первое.\n2. Второе."
        )

    async def test_cache_is_per_textbook(self):
        await summary_cache.put_summary(1, "§ 1. Тема", "Ответ первой книги")
        self.assertIsNone(await summary_cache.get_summary(2, "§ 1. Тема"))

    async def test_repeat_put_replaces_summary(self):
        await summary_cache.put_summary(1, "§ 1. Тема", "Старый")
        await summary_cache.put_summary(1, "§ 1. Тема", "Новый")
        self.assertEqual(await summary_cache.get_summary(1, "§ 1. Тема"), "Новый")

    async def test_empty_summary_is_not_saved(self):
        await summary_cache.put_summary(1, "§ 1. Тема", "   ")
        self.assertIsNone(await summary_cache.get_summary(1, "§ 1. Тема"))

    async def test_extra_spaces_do_not_split_key(self):
        await summary_cache.put_summary(1, "§  1.   Тема", "Текст")
        self.assertEqual(await summary_cache.get_summary(1, "§ 1. Тема"), "Текст")


if __name__ == "__main__":
    unittest.main()
