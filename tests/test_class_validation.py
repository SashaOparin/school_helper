"""Проверка ввода школьного класса в обоих обработчиках."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from config.states import GET_CLASS, MAIN_MENU
from handlers import main_menu_handlers as telegram_handlers
from max_handlers import main_menu_handlers as max_handlers


def telegram_update(text):
    """Собрать минимальный update для ввода класса."""
    return SimpleNamespace(
        effective_message=SimpleNamespace(text=text),
        effective_user=SimpleNamespace(id=101, full_name="Иван Иванов"),
        effective_chat=SimpleNamespace(id=202),
    )


def telegram_context():
    """Собрать контекст с памятью пользователя и заглушкой бота."""
    return SimpleNamespace(
        user_data={},
        bot=SimpleNamespace(send_message=AsyncMock()),
    )


def max_event(text):
    """Собрать минимальное событие MAX с текстом класса."""
    message = SimpleNamespace(
        body=SimpleNamespace(text=text),
        sender=SimpleNamespace(user_id=303, first_name="Иван"),
        answer=AsyncMock(),
    )
    return SimpleNamespace(message=message)


def max_context():
    """Собрать асинхронный контекст MAX."""
    return SimpleNamespace(update_data=AsyncMock(), set_state=AsyncMock())


class TelegramClassValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_valid_classes_update_user_once(self):
        """Значения 1, 11 и строка 5 с пробелами сохраняются одним вызовом."""
        update_user = AsyncMock()
        with (
            patch.object(telegram_handlers, "update_user", new=update_user),
            patch.object(
                telegram_handlers, "is_onboarding_done", new=AsyncMock(return_value=True)
            ),
            patch.object(
                telegram_handlers, "main_menu", new=AsyncMock(return_value=MAIN_MENU)
            ),
        ):
            for raw_value in ("1", "11", " 5 "):
                with self.subTest(raw_value=raw_value):
                    update_user.reset_mock()
                    context = telegram_context()
                    result = await telegram_handlers.get_users_class(
                        telegram_update(raw_value), context
                    )
                    update_user.assert_awaited_once_with(101, int(raw_value))
                    self.assertEqual(context.user_data["class_user"], int(raw_value))
                    self.assertEqual(result, MAIN_MENU)

    async def test_invalid_classes_do_not_update_user(self):
        """Ноль, 12, отрицательное, надстрочная цифра и пустота отклоняются."""
        update_user = AsyncMock()
        with patch.object(telegram_handlers, "update_user", new=update_user):
            for raw_value in ("0", "12", "-1", "²", ""):
                with self.subTest(raw_value=raw_value):
                    update_user.reset_mock()
                    context = telegram_context()
                    result = await telegram_handlers.get_users_class(
                        telegram_update(raw_value), context
                    )
                    update_user.assert_not_awaited()
                    context.bot.send_message.assert_awaited_once()
                    self.assertEqual(result, GET_CLASS)


class MaxClassValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_valid_classes_update_user_once(self):
        """MAX-обработчик принимает 1, 11 и 5 с пробелами."""
        update_user = AsyncMock()
        send_main_menu = AsyncMock()
        with (
            patch.object(max_handlers, "update_user", new=update_user),
            patch.object(max_handlers, "send_main_menu", new=send_main_menu),
        ):
            for raw_value in ("1", "11", " 5 "):
                with self.subTest(raw_value=raw_value):
                    update_user.reset_mock()
                    context = max_context()
                    await max_handlers.get_users_class(max_event(raw_value), context)
                    update_user.assert_awaited_once_with(303, int(raw_value))
                    context.update_data.assert_awaited_once_with(
                        class_user=int(raw_value)
                    )

    async def test_invalid_classes_do_not_update_user(self):
        """MAX-обработчик отклоняет все невалидные формы без записи."""
        update_user = AsyncMock()
        send_main_menu = AsyncMock()
        with (
            patch.object(max_handlers, "update_user", new=update_user),
            patch.object(max_handlers, "send_main_menu", new=send_main_menu),
        ):
            for raw_value in ("0", "12", "-1", "²", ""):
                with self.subTest(raw_value=raw_value):
                    update_user.reset_mock()
                    send_main_menu.reset_mock()
                    context = max_context()
                    event = max_event(raw_value)
                    await max_handlers.get_users_class(event, context)
                    update_user.assert_not_awaited()
                    context.update_data.assert_not_awaited()
                    send_main_menu.assert_not_awaited()
                    event.message.answer.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
