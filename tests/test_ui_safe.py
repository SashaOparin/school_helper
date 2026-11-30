"""Безопасные answer/edit: просроченный callback и старое сообщение.

Живой случай: кнопка в сообщении старше ~10 минут. Telegram отклоняет
``answer()`` (BadRequest), а ``edit_message_text`` по такому сообщению уже
не проходит. Сценарий не должен падать: экран приходит новым сообщением.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest

from config.states import MAIN_MENU
from handlers import topic_menu, ui

EXPIRED = "Query is too old and response timeout expired or query id is invalid"
STALE_MESSAGE = "Message can't be edited"
NOT_MODIFIED = (
    "Message is not modified: specified new message content and reply markup "
    "are exactly the same as a current content and reply markup of the message"
)


def make_query(*, answer=None, edit=None, with_message=True):
    query = SimpleNamespace(
        data="tshow:done",
        answer=AsyncMock(side_effect=answer),
        edit_message_text=AsyncMock(side_effect=edit),
    )
    if with_message:
        query.message = SimpleNamespace(
            message_id=7,
            reply_text=AsyncMock(return_value=SimpleNamespace(message_id=8)),
        )
    return query


def markup():
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("В меню", callback_data="main_menu")]]
    )


class SafeAnswerTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_callback_does_not_raise(self):
        """Просроченный callback: BadRequest поглощается, сценарий живёт."""
        query = make_query(answer=BadRequest(EXPIRED))

        self.assertFalse(await ui.safe_answer(query))

        query.answer.assert_awaited_once()

    async def test_successful_answer_passes_text_and_alert(self):
        """Обычный ответ передаёт текст и show_alert без изменений."""
        query = make_query()

        self.assertTrue(await ui.safe_answer(query, "Готово", show_alert=True))

        query.answer.assert_awaited_once_with("Готово", show_alert=True)


class SafeEditTests(unittest.IsolatedAsyncioTestCase):
    async def test_stale_message_gets_new_message(self):
        """Правка старого сообщения: BadRequest → новый экран через reply_text."""
        query = make_query(edit=BadRequest(STALE_MESSAGE))
        keyboard = markup()

        result = await ui.safe_edit(query, "Экран", reply_markup=keyboard)

        query.edit_message_text.assert_awaited_once()
        query.message.reply_text.assert_awaited_once()
        sent = query.message.reply_text.await_args
        self.assertEqual(sent.args[0], "Экран")
        self.assertIs(sent.kwargs["reply_markup"], keyboard)
        self.assertEqual(result.message_id, 8)

    async def test_not_modified_sends_nothing(self):
        """Повторная отрисовка того же экрана — молча выходим."""
        query = make_query(edit=BadRequest(NOT_MODIFIED))

        self.assertIsNone(await ui.safe_edit(query, "Экран"))

        query.edit_message_text.assert_awaited_once()
        query.message.reply_text.assert_not_awaited()

    async def test_successful_edit_keeps_keyword_text(self):
        """Удачная правка не дублирует сообщение, стиль text= сохраняется."""
        query = make_query()

        self.assertIsNone(await ui.safe_edit(query, text="Экран"))

        query.edit_message_text.assert_awaited_once_with(text="Экран")
        query.message.reply_text.assert_not_awaited()

    async def test_no_message_means_no_crash(self):
        """Нечем ответить на старое сообщение — просто выходим без исключения."""
        query = make_query(edit=BadRequest(STALE_MESSAGE), with_message=False)

        self.assertIsNone(await ui.safe_edit(query, "Экран"))


class HandlerScenarioTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_button_on_topics_screen_shows_new_screen(self):
        """Кнопка старого экрана: ответ просрочен, правка невозможна — экран новый."""
        query = make_query(answer=BadRequest(EXPIRED), edit=BadRequest(STALE_MESSAGE))
        update = SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=10),
            effective_chat=SimpleNamespace(id=20),
        )
        context = SimpleNamespace(
            user_data={},
            bot=SimpleNamespace(send_message=AsyncMock()),
            job_queue=None,
        )

        result = await topic_menu.show_done_topics(update, context)

        self.assertEqual(result, MAIN_MENU)
        query.message.reply_text.assert_awaited_once()
        text = query.message.reply_text.await_args.args[0]
        self.assertIn("Пройденные темы", text)


if __name__ == "__main__":
    unittest.main()
