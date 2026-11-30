"""Устойчивый разбор ответа модели: заборы, текст вокруг, повторный запрос.

Модель на плотном расписании иногда добавляет markdown или пояснения вокруг
JSON. Проверяем, что такой ответ всё равно разбирается, а при полной неудаче
делается ровно один повторный запрос с ужесточённым промптом.
"""

import json
import unittest
from unittest.mock import AsyncMock, patch

from services import gpt_schedule


def schedule_item(subject="Математика", number=1):
    """Вернуть валидный урок понедельника."""
    return {
        "day": "понедельник",
        "subject": subject,
        "start_time": "09:00",
        "end_time": "09:45",
        "number_subject": number,
        "room": "12",
    }


def schedule_payload(items):
    """Сериализовать пакет уроков так, как его вернула бы модель."""
    return json.dumps({"shift": 1, "schedule_items": items}, ensure_ascii=False)


class ResponseExtractionTests(unittest.TestCase):
    """JSON достаётся из ответа с обёрткой или текстом вокруг."""

    def test_markdown_fence_is_parsed(self):
        """Ответ в ```json-заборе разбирается."""
        raw = f"""```json
{schedule_payload([schedule_item()])}
```"""
        items, shift = gpt_schedule.parse_schedule_response(raw)

        self.assertEqual(shift, 1)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["subject"], "Математика")

    def test_text_around_object_is_parsed(self):
        """Пояснения до и после объекта не мешают разбору."""
        raw = "Вот расписание: " + schedule_payload([schedule_item()]) + " Спасибо"
        items, _shift = gpt_schedule.parse_schedule_response(raw)

        self.assertEqual([item["subject"] for item in items], ["Математика"])

    def test_valid_object_is_chosen_among_two(self):
        """Из двух объектов берётся тот, где есть список уроков."""
        first = '{"note": "черновик", "schedule_items": "нет"}'
        second = schedule_payload(
            [schedule_item("История", 1), schedule_item("Алгебра", 2)]
        )
        items, _shift = gpt_schedule.parse_schedule_response(first + " " + second)

        self.assertEqual(
            [item["subject"] for item in items], ["История", "Алгебра"]
        )

    def test_braces_inside_strings_do_not_break_scan(self):
        """Скобки и кавычки внутри строк не ломают поиск объекта."""
        tricky = schedule_item('Математика {база} "профиль"')
        raw = "Ответ: " + schedule_payload([tricky]) + " конец"
        items, _shift = gpt_schedule.parse_schedule_response(raw)

        self.assertEqual(items[0]["subject"], 'Математика {база} "профиль"')

    def test_answer_without_json_raises_clear_error(self):
        """Текст без JSON даёт понятную причину, а не JSONDecodeError."""
        with self.assertRaises(ValueError) as caught:
            gpt_schedule.parse_schedule_response("Не вижу расписания на фото")

        self.assertIn("формате JSON", str(caught.exception))


class RetryTests(unittest.IsolatedAsyncioTestCase):
    """Повторный запрос к модели после неудачи разбора."""

    async def test_retry_after_unparsed_answer(self):
        """Второй ответ с JSON принимается, модель вызвана дважды."""
        ask = AsyncMock(
            side_effect=[
                "Расписание выглядит так, но JSON не получился",
                "```json " + schedule_payload([schedule_item()]) + " ```",
            ]
        )
        add = AsyncMock()
        with (
            patch.object(gpt_schedule.llm, "ask_image", new=ask),
            patch.object(gpt_schedule, "add_schedule_items", new=add),
            patch.object(gpt_schedule, "set_user_shift", new=AsyncMock()),
        ):
            added = await gpt_schedule.get_schedule_from_gpt(10, "data:image/jpeg;base64,AA")

        self.assertEqual(added, 1)
        self.assertEqual(ask.await_count, 2)
        self.assertEqual(add.await_count, 1)
        self.assertIn("Верни ТОЛЬКО JSON", ask.await_args_list[1].args[1])
        self.assertEqual(ask.await_args_list[1].kwargs["max_tokens"], 4000)

    async def test_two_failures_raise_with_attempts(self):
        """Два невалидных ответа подряд: ValueError про формат и попытки."""
        ask = AsyncMock(return_value="совсем не JSON")
        add = AsyncMock()
        with (
            patch.object(gpt_schedule.llm, "ask_image", new=ask),
            patch.object(gpt_schedule, "add_schedule_items", new=add),
            patch.object(gpt_schedule, "set_user_shift", new=AsyncMock()),
        ):
            with self.assertRaises(ValueError) as caught:
                await gpt_schedule.get_schedule_from_gpt(10, "data:image/jpeg;base64,AA")

        message = str(caught.exception)
        self.assertIn("формате JSON", message)
        self.assertIn("2", message)
        self.assertEqual(ask.await_count, 2)
        add.assert_not_awaited()

    async def test_validation_error_is_not_retried(self):
        """Неверный день недели — ошибка данных, повтор запроса не нужен."""
        bad = schedule_item()
        bad["day"] = "сегодня"
        ask = AsyncMock(return_value=schedule_payload([bad]))
        with (
            patch.object(gpt_schedule.llm, "ask_image", new=ask),
            patch.object(gpt_schedule, "add_schedule_items", new=AsyncMock()),
            patch.object(gpt_schedule, "set_user_shift", new=AsyncMock()),
        ):
            with self.assertRaises(ValueError):
                await gpt_schedule.get_schedule_from_gpt(10, "data:image/jpeg;base64,AA")

        self.assertEqual(ask.await_count, 1)


if __name__ == "__main__":
    unittest.main()
