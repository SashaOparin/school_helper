import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from handlers import main_menu_handlers


class NoDailyReminderTests(unittest.IsolatedAsyncioTestCase):
    async def test_main_menu_does_not_schedule_run_daily(self):
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=42),
            effective_chat=SimpleNamespace(id=42),
            callback_query=None,
        )
        context = SimpleNamespace(
            job_queue=Mock(),
            user_data={},
            bot=SimpleNamespace(send_message=AsyncMock()),
        )
        with patch.object(
            main_menu_handlers, "get_schedule_items", new=AsyncMock(return_value=[])
        ), patch.object(main_menu_handlers, "inline_menu", return_value=None):
            state = await main_menu_handlers.main_menu(update, context)

        context.job_queue.run_daily.assert_not_called()
        context.bot.send_message.assert_awaited()
        self.assertEqual(state, main_menu_handlers.MAIN_MENU)

    def test_source_has_no_reminder_import_or_run_daily(self):
        source = Path(main_menu_handlers.__file__).read_text(encoding="utf-8")
        self.assertNotIn("run_daily", source)
        self.assertNotIn("handlers.job_reminder", source)


if __name__ == "__main__":
    unittest.main()
