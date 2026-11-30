"""Идемпотентная запись расписания: повторное фото не плодит дубли.

Проверяется, что ``add_schedule_items`` пропускает уже сохранённые уроки по
ключу (день, номер, предмет без учёта регистра, время, кабинет), возвращает
число реально добавленных строк и отсекает дубли внутри одного пакета.
"""

import os
import tempfile
import unittest

import aiosqlite

from db import database
from db.schedule_crud import add_schedule_items


def lesson(
    subject="Математика",
    number=1,
    day="понедельник",
    start="09:00",
    end="09:45",
    room="12",
):
    """Вернуть урок в том виде, в каком его отдаёт разбор фото."""
    return {
        "day": day,
        "subject": subject,
        "start_time": start,
        "end_time": end,
        "number_subject": number,
        "room": room,
    }


def package():
    """Пакет из трёх уроков одного дня; у третьего нет кабинета и конца."""
    return [
        lesson("Математика", 1),
        lesson("История", 2, start="09:55", end="10:40", room="7"),
        lesson("Физкультура", 3, start="10:50", end="", room=""),
    ]


class ScheduleDedupeTests(unittest.IsolatedAsyncioTestCase):
    """Повторная и частично повторная загрузка на настоящей SQLite-базе."""

    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_cwd = os.getcwd()
        os.chdir(self.temp_dir.name)
        await database.create_tables(None)

    async def asyncTearDown(self):
        os.chdir(self.old_cwd)
        self.temp_dir.cleanup()

    async def _rows(self, tg_id=10):
        async with aiosqlite.connect("lead.db") as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT * FROM schedule WHERE tg_id = ? ORDER BY id", (tg_id,)
            )
            rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def test_same_package_twice_adds_nothing_second_time(self):
        """Два вызова с одним набором из 3 уроков: 3 строки, второй вернул 0."""
        first = await add_schedule_items(package(), 10)
        second = await add_schedule_items(package(), 10)

        rows = await self._rows()
        self.assertEqual(first, 3)
        self.assertEqual(second, 0)
        self.assertEqual(len(rows), 3)
        self.assertEqual(
            [row["subject"] for row in rows],
            ["Математика", "История", "Физкультура"],
        )

    async def test_partial_overlap_adds_only_new_lesson(self):
        """2 из 3 уроков совпадают: добавлен один, вернулось 1."""
        await add_schedule_items(package(), 10)
        new_lesson = lesson("География", 4, start="11:40", end="12:25", room="205")

        added = await add_schedule_items(package()[:2] + [new_lesson], 10)

        rows = await self._rows()
        self.assertEqual(added, 1)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[-1]["subject"], "География")

    async def test_subject_case_does_not_create_duplicate(self):
        """«Математика» и «математика» — один и тот же урок."""
        await add_schedule_items([lesson("Математика", 1)], 10)

        added = await add_schedule_items([lesson("математика", 1)], 10)

        rows = await self._rows()
        self.assertEqual(added, 0)
        self.assertEqual(len(rows), 1)

    async def test_duplicates_inside_one_package_collapse(self):
        """Один и тот же урок дважды в пакете записывается один раз."""
        doubled = [lesson("Алгебра", 5), lesson("Алгебра", 5)]

        added = await add_schedule_items(doubled, 10)

        rows = await self._rows()
        self.assertEqual(added, 1)
        self.assertEqual(len(rows), 1)

    async def test_other_student_gets_own_copy(self):
        """Чужой tg_id не считается дублем: у каждого ученика своё расписание."""
        await add_schedule_items(package(), 10)

        added = await add_schedule_items([lesson("Математика", 1)], 11)

        self.assertEqual(added, 1)
        self.assertEqual(len(await self._rows(10)), 3)
        self.assertEqual(len(await self._rows(11)), 1)


if __name__ == "__main__":
    unittest.main()
