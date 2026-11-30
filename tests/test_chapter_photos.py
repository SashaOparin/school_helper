"""Удаление фотографий полной главы при смене экрана."""

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram.error import TelegramError

from config.states import MAIN_MENU
from handlers import nav, topic_menu, ui


class ChapterPhotoTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_images_tracks_message_ids(self):
        update = SimpleNamespace(
            callback_query=None,
            effective_chat=SimpleNamespace(id=20),
            effective_user=SimpleNamespace(id=10),
        )
        context = SimpleNamespace(
            user_data={},
            bot=SimpleNamespace(
                send_photo=AsyncMock(
                    side_effect=[
                        SimpleNamespace(message_id=11),
                        SimpleNamespace(message_id=12),
                    ]
                )
            ),
        )
        images = [(Path("first.png"), "Рис. 1"), (Path("second.png"), "Рис. 2")]

        await topic_menu._send_chapter_images(update, context, images)

        self.assertEqual(
            context.user_data.get("chapter_photo_ids"), [(20, 11), (20, 12)]
        )

    async def test_clear_screen_photos_deletes_and_resets(self):
        context = SimpleNamespace(
            user_data={"chapter_photo_ids": [(20, 11), (20, 12)]},
            bot=SimpleNamespace(delete_message=AsyncMock()),
        )
        clear = ui.clear_screen_photos

        await clear(context)

        self.assertEqual(
            [item.args for item in context.bot.delete_message.await_args_list],
            [(20, 11), (20, 12)],
        )
        self.assertNotIn("chapter_photo_ids", context.user_data)

    async def test_clear_screen_photos_ignores_delete_errors(self):
        context = SimpleNamespace(
            user_data={"chapter_photo_ids": [(20, 11)]},
            bot=SimpleNamespace(
                delete_message=AsyncMock(side_effect=TelegramError("already deleted"))
            ),
        )

        try:
            await ui.clear_screen_photos(context)
        except TelegramError as error:
            self.fail(f"Ошибка удаления не должна ронять сценарий: {error}")

        self.assertNotIn("chapter_photo_ids", context.user_data)

    async def test_go_back_calls_clear(self):
        update = SimpleNamespace(
            callback_query=None,
            effective_user=SimpleNamespace(id=10),
            effective_chat=SimpleNamespace(id=20),
        )
        context = SimpleNamespace(user_data={})
        clear = AsyncMock()
        render = AsyncMock(return_value=MAIN_MENU)

        with (
            patch("handlers.nav.clear_screen_photos", new=clear),
            patch.object(nav, "_render_menu", new=render),
        ):
            result = await nav.go_back(update, context)

        self.assertEqual(result, MAIN_MENU)
        clear.assert_awaited_once_with(context)
        render.assert_awaited_once_with(update, context)


if __name__ == "__main__":
    unittest.main()
