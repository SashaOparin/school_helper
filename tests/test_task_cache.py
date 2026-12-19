"""Кэш заданий, разбор JSON контрольной и ответы на вежливость без модели."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from db import textbook_crud
from handlers.gpt_handlers import looks_off_topic, small_talk_reply
from handlers.trening_handlers import _parse_control_items
from services import task_cache


class ParseControlItemsTests(unittest.TestCase):
    def test_valid_json_is_parsed(self):
        text = json.dumps(
            {"items": [{"q": "Что такое скорость?", "a": "Путь за единицу времени"}]},
            ensure_ascii=False,
        )
        self.assertEqual(
            _parse_control_items(text),
            [{"q": "Что такое скорость?", "a": "Путь за единицу времени"}],
        )

    def test_json_inside_markdown_fence(self):
        text = '```json\n{"items":[{"q":"Вопрос","a":"Ответ"}]}\n```'
        self.assertEqual(_parse_control_items(text), [{"q": "Вопрос", "a": "Ответ"}])

    def test_garbage_returns_empty(self):
        self.assertEqual(_parse_control_items("1. Вопрос;2. Вопрос"), [])

    def test_empty_answer_kept_as_empty_string(self):
        text = '{"items":[{"q":"Вопрос"}]}'
        self.assertEqual(_parse_control_items(text), [{"q": "Вопрос", "a": ""}])


class TaskCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.patch = patch.object(
            textbook_crud, "DB_PATH", str(Path(self.tempdir.name) / "lead.db")
        )
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tempdir.cleanup()

    async def test_missing_task_returns_none(self):
        self.assertIsNone(await task_cache.get_task("control", 1, "§ 1. Тема"))

    async def test_task_round_trip(self):
        payload = [{"q": "Вопрос", "a": "Ответ"}]
        await task_cache.put_task("control", 1, "§ 1. Тема", payload)
        self.assertEqual(await task_cache.get_task("control", 1, "§ 1. Тема"), payload)

    async def test_kind_and_textbook_are_part_of_key(self):
        await task_cache.put_task("control", 1, "§ 1. Тема", [{"q": "В", "a": "О"}])
        self.assertIsNone(await task_cache.get_task("quiz", 1, "§ 1. Тема"))
        self.assertIsNone(await task_cache.get_task("control", 2, "§ 1. Тема"))


class SmallTalkTests(unittest.TestCase):
    def test_greeting_is_answered_without_model(self):
        self.assertIn("Привет", small_talk_reply("привет!"))

    def test_thanks_is_answered_without_model(self):
        self.assertIn("Не за что", small_talk_reply("Спасибо"))

    def test_real_question_goes_to_model(self):
        self.assertIsNone(small_talk_reply("Объясни, что такое скорость"))


class OffTopicTests(unittest.TestCase):
    """Вопрос не по главе: бот не отвечает по существу и не зовёт модель."""

    CHAPTER = (
        "Функция — зависимость одной переменной от другой. "
        "График линейной функции y = kx + b — прямая."
    )

    def test_other_subject_is_refused(self):
        self.assertTrue(looks_off_topic("Как дышат кролики?", self.CHAPTER))

    def test_question_about_chapter_passes(self):
        self.assertFalse(looks_off_topic("Как построить график функции?", self.CHAPTER))

    def test_service_words_only_are_not_judged(self):
        self.assertFalse(looks_off_topic("Объясни, пожалуйста", self.CHAPTER))

    def test_empty_chapter_does_not_block(self):
        self.assertFalse(looks_off_topic("Как дышат кролики?", ""))


if __name__ == "__main__":
    unittest.main()
