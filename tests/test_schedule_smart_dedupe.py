"""Умная дедупликация уроков расписания: частичные повторы дополняют строку, а не дублируют."""

import os
import tempfile
import unittest

import aiosqlite

from db import database
from db.schedule_crud import add_schedule_items
from handlers.schedule import render_schedule


def item(subject="География", start="08:55", end="09:35", number=2, room="", day="среда"):
    return {
        "day": day,
        "subject": subject,
        "start_time": start,
        "end_time": end,
        "number_subject": number,
        "room": room,
    }


class SmartScheduleDedupeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.getcwd()
        os.chdir(self.tmp.name)
        await database.create_tables(None)

    async def asyncTearDown(self):
        os.chdir(self.old)
        self.tmp.cleanup()

    async def rows(self):
        async with aiosqlite.connect("lead.db") as db:
            cur = await db.execute("SELECT * FROM schedule ORDER BY id")
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, r)) for r in await cur.fetchall()]

    async def test_partial_without_room_then_full_with_room_merges(self):
        first = await add_schedule_items([item(room="", number=2)], 10)
        second = await add_schedule_items([item(room="214", number=2)], 10)
        rows = await self.rows()
        self.assertEqual(first, 1)
        self.assertEqual(second, 0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["room"], "214")

    async def test_zero_number_enriched_on_repeat(self):
        await add_schedule_items([item(subject="Разговоры о важном", start="08:05", number=0, room="")], 10)
        added = await add_schedule_items([item(subject="Разговоры о важном", start="08:05", number=1, room="109")], 10)
        rows = await self.rows()
        self.assertEqual(added, 0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["number_subject"], 1)
        self.assertEqual(rows[0]["room"], "109")

    async def test_batch_duplicates_collapse_with_best_fields(self):
        added = await add_schedule_items(
            [item(room=""), item(room="214")], 10
        )
        rows = await self.rows()
        self.assertEqual(added, 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["room"], "214")

    async def test_two_real_lessons_same_subject_different_times_kept(self):
        added = await add_schedule_items(
            [
                item(subject="Русский язык", start="10:55", end="11:35"),
                item(subject="Русский язык", start="12:35", end="13:15"),
            ],
            10,
        )
        self.assertEqual(added, 2)
        self.assertEqual(len(await self.rows()), 2)

    async def test_untimed_duplicate_does_not_create_ghost_row(self):
        await add_schedule_items([item(subject="Алгебра", start="09:55", end="10:35", room="207")], 10)
        added = await add_schedule_items([item(subject="Алгебра", start="", end="", number=0, room="207")], 10)
        self.assertEqual(added, 0)
        self.assertEqual(len(await self.rows()), 1)

    def test_render_dedupes_same_subject_in_same_slot_and_merges_room(self):
        rows = [
            {"id": 1, "day": "среда", "subject": "География", "number_subject": 2, "start_time": "08:55", "end_time": "09:35", "room": "", "status": "active"},
            {"id": 2, "day": "среда", "subject": "География", "number_subject": 2, "start_time": "08:55", "end_time": "09:35", "room": "214", "status": "active"},
        ]
        text = "\n".join(render_schedule(rows))
        self.assertEqual(text.count("География"), 1, text)
        self.assertIn("каб. 214", text)
        self.assertNotIn("• ", text)


if __name__ == "__main__":
    unittest.main()
