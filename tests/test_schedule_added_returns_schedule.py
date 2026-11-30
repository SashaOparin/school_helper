"""Переход после завершения добавления расписания."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from config.states import TEMPLES
from handlers import schedule as schedule_handlers


class ScheduleAddedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.query = SimpleNamespace()
        self.update = SimpleNamespace(
            callback_query=self.query,
            effective_user=SimpleNamespace(id=123),
            effective_message=SimpleNamespace(reply_text=AsyncMock()),
        )
        self.context = SimpleNamespace(user_data={})

        for name in (
            "get_schedule_items",
            "open_schedule",
            "main_menu",
            "_show_schedule_upload",
            "safe_answer",
        ):
            mock = AsyncMock()
            patcher = patch.object(schedule_handlers, name, mock)
            patcher.start()
            self.addCleanup(patcher.stop)
            setattr(self, name.lstrip("_"), mock)

    async def test_added_with_lessons_opens_schedule(self):
        self.get_schedule_items.return_value = [{"id": 1}, {"id": 2}, {"id": 3}]
        self.open_schedule.return_value = TEMPLES

        result = await schedule_handlers.schedule_added(self.update, self.context)

        self.assertEqual(result, TEMPLES)
        self.get_schedule_items.assert_awaited_once_with(123)
        self.open_schedule.assert_awaited_once_with(
            self.update, self.context, answer=False
        )
        self.main_menu.assert_not_awaited()
        self.safe_answer.assert_awaited_once_with(
            self.query, "Расписание сохранено"
        )

    async def test_added_without_lessons_shows_upload(self):
        self.get_schedule_items.return_value = []
        self.show_schedule_upload.return_value = TEMPLES

        result = await schedule_handlers.schedule_added(self.update, self.context)

        self.assertEqual(result, TEMPLES)
        self.get_schedule_items.assert_awaited_once_with(123)
        self.show_schedule_upload.assert_awaited_once_with(
            self.query, text=schedule_handlers.NO_LESSONS_TEXT
        )
        self.open_schedule.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
