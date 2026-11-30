"""Связная нумерация уроков внутри дня.

Если модель не распознала номер хотя бы одного урока, весь день
перенумеровывается по времени: параллельные (одинаковое начало) делят
один номер, каждый следующий по времени получает следующий.
"""

import unittest

from handlers import schedule as schedule_handlers


RENUMBER_NOTE = schedule_handlers.RENUMBER_NOTE


def lesson(
    row_id,
    subject,
    number,
    start="",
    *,
    end=None,
    day="понедельник",
    room="",
):
    return {
        "id": row_id,
        "subject": subject,
        "tg_id": 10,
        "day": day,
        "number_subject": number,
        "start_time": start,
        "end_time": (end if end is not None else "09:45") if start else "",
        "room": room,
        "description": "",
        "status": "active",
    }


def render_text(items):
    return "\n".join(schedule_handlers.render_schedule(items))


def line_with(text, subject):
    for line in text.splitlines():
        if subject in line:
            return line
    raise AssertionError(f"нет строки с {subject!r} в:\n{text}")


class ScheduleNumberingTests(unittest.TestCase):
    def test_zero_numbers_renumber_whole_day_by_time(self):
        """[0, 0, 5, 6, 9] → 1, 1 (параллельные), 2, 3, 4."""
        items = [
            lesson(1, "Психологический тренинг", 0, "08:05"),
            lesson(2, "Музыка", 0, "08:05"),
            lesson(3, "Математика", 5, "09:00"),
            lesson(4, "История", 6, "10:00"),
            lesson(5, "Физика", 9, "11:00"),
        ]

        text = render_text(items)

        self.assertTrue(
            line_with(text, "Психологический тренинг").startswith("1. "), text
        )
        self.assertTrue(line_with(text, "Музыка").startswith("• "), text)
        self.assertTrue(line_with(text, "Математика").startswith("2. "), text)
        self.assertTrue(line_with(text, "История").startswith("3. "), text)
        self.assertTrue(line_with(text, "Физика").startswith("4. "), text)
        self.assertNotIn("5. ", text)
        self.assertNotIn("9. ", text)
        self.assertIn(RENUMBER_NOTE, text)

    def test_day_without_zero_numbers_is_untouched(self):
        """Все номера распознаны — исходные номера и никакого примечания."""
        items = [
            lesson(1, "Математика", 2, "08:05"),
            lesson(2, "История", 3, "09:00"),
        ]

        text = render_text(items)

        self.assertTrue(line_with(text, "Математика").startswith("2. "), text)
        self.assertTrue(line_with(text, "История").startswith("3. "), text)
        self.assertNotIn("1. ", text)
        self.assertNotIn(RENUMBER_NOTE, text)

    def test_parallel_lessons_at_same_start_share_number(self):
        """08:05 два урока — один номер, 08:55 — следующий."""
        items = [
            lesson(1, "Английский язык", 0, "08:05"),
            lesson(2, "Немецкий язык", 0, "08:05"),
            lesson(3, "География", 0, "08:55"),
        ]

        text = render_text(items)

        self.assertTrue(line_with(text, "Английский язык").startswith("1. "), text)
        self.assertTrue(line_with(text, "Немецкий язык").startswith("• "), text)
        self.assertTrue(line_with(text, "География").startswith("2. "), text)
        self.assertNotIn("3. ", text)

    def test_note_appears_only_for_renumbered_day(self):
        """Примечание одно на всё расписание и стоит последней строкой."""
        items = [
            lesson(1, "Математика", 1, "08:05", day="понедельник"),
            lesson(2, "История", 2, "09:00", day="понедельник"),
            lesson(3, "Физика", 0, "08:05", day="вторник"),
            lesson(4, "Химия", 7, "09:00", day="вторник"),
        ]

        text = render_text(items)

        self.assertEqual(text.count(RENUMBER_NOTE), 1)
        # Понедельник с распознанными номерами не тронут.
        self.assertTrue(line_with(text, "Математика").startswith("1. "), text)
        self.assertTrue(line_with(text, "История").startswith("2. "), text)
        # Вторник перенумерован заново.
        self.assertTrue(line_with(text, "Физика").startswith("1. "), text)
        self.assertTrue(line_with(text, "Химия").startswith("2. "), text)
        last_line = [line for line in text.splitlines() if line.strip()][-1]
        self.assertIn(RENUMBER_NOTE, last_line)

    def test_lesson_without_time_and_number_still_gets_number(self):
        """Урок без времени и номера тоже получает номер по порядку."""
        items = [
            lesson(1, "Музыка", 0),
            lesson(2, "Психологический тренинг", 0),
        ]

        text = render_text(items)

        self.assertTrue(line_with(text, "Музыка").startswith("1. "), text)
        self.assertTrue(
            line_with(text, "Психологический тренинг").startswith("2. "), text
        )
        self.assertIn(RENUMBER_NOTE, text)

    def test_empty_room_keeps_no_room_label(self):
        """Пустой кабинет не превращается в «каб.»."""
        text = render_text([lesson(1, "Математика", 0, "08:05")])
        self.assertNotIn("каб.", text)
        self.assertTrue(line_with(text, "Математика").startswith("1. "), text)

        with_room = render_text([lesson(1, "Математика", 0, "08:05", room="12")])
        self.assertIn("каб. 12", with_room)

    def test_input_order_is_sorted_by_start_time(self):
        """Порядок в базе не важен: строки идут по времени, номера исходные."""
        items = [
            lesson(1, "Физика", 1, "10:00"),
            lesson(2, "Математика", 3, "08:05"),
            lesson(3, "История", 2, "09:00"),
        ]

        text = render_text(items)

        self.assertTrue(line_with(text, "Математика").startswith("3. "), text)
        self.assertTrue(line_with(text, "История").startswith("2. "), text)
        self.assertTrue(line_with(text, "Физика").startswith("1. "), text)
        self.assertLess(text.index("Математика"), text.index("История"))
        self.assertLess(text.index("История"), text.index("Физика"))
        self.assertNotIn(RENUMBER_NOTE, text)


if __name__ == "__main__":
    unittest.main()
