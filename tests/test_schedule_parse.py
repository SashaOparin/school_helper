"""Проверки разбора времени и очистки списка уроков."""

import json
import unittest

from handlers.schedule import _parse_time_range
from services.gpt_schedule import parse_schedule_items


def schedule_item():
    """Вернуть отдельный валидный элемент расписания."""
    return {
        "day": "понедельник",
        "subject": "Математика",
        "start_time": "09:00",
        "end_time": "09:45",
        "number_subject": 1,
        "room": "12",
    }


def schedule_payload(items):
    """Сериализовать список уроков в ответ модели."""
    return json.dumps({"schedule_items": items}, ensure_ascii=False)


class LessonTimeTests(unittest.TestCase):
    def test_valid_time_range(self):
        """Интервал 09:00-09:45 разбирается на начало и конец."""
        self.assertEqual(_parse_time_range("09:00-09:45"), ("09:00", "09:45"))

    def test_invalid_time_ranges_return_none(self):
        """Неполное время, обратный интервал и мусор отклоняются."""
        for value in ("9:5", "10:00-09:00", "мусор"):
            with self.subTest(value=value):
                self.assertIsNone(_parse_time_range(value))


class ScheduleValidationTests(unittest.TestCase):
    def test_schedule_is_trimmed_and_normalized(self):
        """Обёртка и пробелы удаляются, а время и номер нормализуются."""
        item = schedule_item()
        item.update(
            day=" Понедельник ",
            subject="  Математика   базовая  ",
            start_time="9:00",
            end_time=" 09:45 ",
            number_subject=" 1 ",
            room=" 12 ",
        )
        raw = "```json\n" + schedule_payload([item]) + "\n```"

        self.assertEqual(
            parse_schedule_items(raw),
            [
                {
                    "day": "понедельник",
                    "subject": "Математика базовая",
                    "start_time": "09:00",
                    "end_time": "09:45",
                    "number_subject": 1,
                    "room": "12",
                }
            ],
        )

    def test_empty_schedule_is_rejected(self):
        """Пустой список уроков вызывает ValueError."""
        with self.assertRaises(ValueError):
            parse_schedule_items(schedule_payload([]))

    def test_forty_one_lessons_are_rejected(self):
        """Список из 41 урока превышает ограничение и отклоняется."""
        with self.assertRaises(ValueError):
            parse_schedule_items(schedule_payload([schedule_item() for _ in range(41)]))

    def test_unknown_weekday_is_rejected(self):
        """Неизвестный день недели вызывает ValueError."""
        item = schedule_item()
        item["day"] = "сегодня"
        with self.assertRaises(ValueError):
            parse_schedule_items(schedule_payload([item]))

    def test_lesson_number_thirteen_is_rejected(self):
        """Номер урока 13 находится вне допустимого диапазона."""
        item = schedule_item()
        item["number_subject"] = 13
        with self.assertRaises(ValueError):
            parse_schedule_items(schedule_payload([item]))


if __name__ == "__main__":
    unittest.main()
