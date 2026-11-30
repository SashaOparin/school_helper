"""После ввода класса информационное сообщение не дублирует кнопочный экран."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from config.states import GET_CLASS, MAIN_MENU, ONBOARDING
from handlers import main_menu_handlers


def make_update(text):
    return SimpleNamespace(
        effective_message=SimpleNamespace(text=text),
        effective_user=SimpleNamespace(
            id=101,
            first_name="Иван",
            full_name="Иван Иванов",
        ),
        effective_chat=SimpleNamespace(id=202),
    )


def make_context():
    return SimpleNamespace(
        user_data={},
        bot=SimpleNamespace(send_message=AsyncMock()),
    )


class ClassInputMenuTests(unittest.IsolatedAsyncioTestCase):
    async def run_get_users_class(self, text, onboarding_done):
        update = make_update(text)
        context = make_context()
        show_onboarding = AsyncMock(return_value=ONBOARDING)
        main_menu = AsyncMock(return_value=MAIN_MENU)
        is_onboarding_done = AsyncMock(return_value=onboarding_done)
        update_user = AsyncMock()
        set_first_name = AsyncMock()

        with (
            patch.object(
                main_menu_handlers, "is_onboarding_done", new=is_onboarding_done
            ),
            patch.object(main_menu_handlers, "update_user", new=update_user),
            patch.object(main_menu_handlers, "set_first_name", new=set_first_name),
            # get_users_class импортирует show_onboarding локально внутри функции.
            patch("handlers.onboarding.show_onboarding", new=show_onboarding),
            patch.object(main_menu_handlers, "main_menu", new=main_menu),
        ):
            result = await main_menu_handlers.get_users_class(update, context)

        return result, update, context, show_onboarding, main_menu, update_user

    def assert_info_message_without_keyboard(self, context):
        context.bot.send_message.assert_awaited_once_with(
            chat_id=202,
            text="Информация о тебе: Иван Иванов 7 класс",
        )
        self.assertNotIn(
            "reply_markup", context.bot.send_message.await_args.kwargs
        )

    async def test_class_input_onboarding_has_no_menu(self):
        result, update, context, show_onboarding, main_menu, _ = (
            await self.run_get_users_class("7", onboarding_done=False)
        )

        self.assertEqual(result, ONBOARDING)
        self.assert_info_message_without_keyboard(context)
        show_onboarding.assert_awaited_once_with(update, context)
        main_menu.assert_not_awaited()

    async def test_class_input_returning_user_single_menu(self):
        result, update, context, show_onboarding, main_menu, _ = (
            await self.run_get_users_class("7", onboarding_done=True)
        )

        self.assertEqual(result, MAIN_MENU)
        self.assert_info_message_without_keyboard(context)
        main_menu.assert_awaited_once_with(update, context)
        show_onboarding.assert_not_awaited()

    async def test_invalid_class_no_menu(self):
        result, _, context, show_onboarding, main_menu, update_user = (
            await self.run_get_users_class("12", onboarding_done=False)
        )

        self.assertEqual(result, GET_CLASS)
        context.bot.send_message.assert_awaited_once_with(
            chat_id=202,
            text=(
                "Неверный формат класса. Напиши только номер класса без букв "
                "или нет такого класса."
            ),
        )
        self.assertNotIn(
            "reply_markup", context.bot.send_message.await_args.kwargs
        )
        update_user.assert_not_awaited()
        show_onboarding.assert_not_awaited()
        main_menu.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
