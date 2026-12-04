"""Карточка темы: нажатие кнопки не должно падать на недоступном сообщении.

Telegram отдаёт callback без сообщения (``message=None``) или с
``InaccessibleMessage`` для старых сообщений; ``query.edit_message_text``
тогда поднимает ``TypeError: Cannot edit an inaccessible message``, а
``safe_edit`` ловит только ``BadRequest``. Эти тесты фиксируют, что путь
«тема → карточка» и соседние кнопки (``tsubj``, ``tday``, ``nav_back``)
такого падения не допускают.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram import Chat, InaccessibleMessage

from config.states import MAIN_MENU
from handlers import nav, topic_menu


TEXTBOOKS = [{"id": 1, "subject": "Физика", "title": "Физика. 7 класс"}]
TOPICS = [
    {"id": 11, "title": "§ 1. Что изучает физика", "done": False},
    {"id": 12, "title": "§ 2. Некоторые физические термины", "done": False},
]
INACCESSIBLE = "Cannot edit an inaccessible message"


def inaccessible_query(data="t:1"):
    """Callback, у которого сообщение под кнопкой недоступно.

    ``message=None`` — ровно то поле, из-за которого PTB поднимает TypeError.
    """
    return SimpleNamespace(
        data=data,
        message=None,
        from_user=SimpleNamespace(id=10),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(side_effect=TypeError(INACCESSIBLE)),
    )


def callback_update(data="t:1", query=None):
    return SimpleNamespace(
        callback_query=query or inaccessible_query(data),
        effective_user=SimpleNamespace(id=10),
        effective_chat=None,
        effective_message=None,
    )


def callback_context(user_data=None):
    return SimpleNamespace(
        user_data=dict(user_data or {}),
        job_queue=None,
        bot=SimpleNamespace(send_message=AsyncMock()),
    )


def sent_texts(context):
    texts = []
    for call in context.bot.send_message.await_args_list:
        if call.kwargs.get("text") is not None:
            texts.append(call.kwargs["text"])
        elif len(call.args) > 1:
            texts.append(call.args[1])
    return texts


def sent_buttons(context):
    buttons = []
    for call in context.bot.send_message.await_args_list:
        markup = call.kwargs.get("reply_markup")
        if markup is not None:
            buttons.extend(button for row in markup.inline_keyboard for button in row)
    return buttons


class InaccessibleMessageTests(unittest.IsolatedAsyncioTestCase):
    async def test_topic_click_without_user_data_opens_subjects(self):
        """t:1 при пустом user_data — экран предметов, а не TypeError."""
        update = callback_update("t:1")
        context = callback_context()
        with (
            patch.object(topic_menu, "get_user", new=AsyncMock(return_value=None)),
            patch.object(
                topic_menu, "get_textbooks", new=AsyncMock(return_value=TEXTBOOKS)
            ),
            patch.object(
                topic_menu, "get_schedule_items", new=AsyncMock(return_value=[])
            ),
            patch.object(
                topic_menu, "get_first_name", new=AsyncMock(return_value="")
            ),
        ):
            result = await topic_menu.pick_topic(update, context)

        self.assertEqual(result, MAIN_MENU)
        self.assertIn("поработаем сегодня", " ".join(sent_texts(context)))
        self.assertIn("tsubj:1", {button.callback_data for button in sent_buttons(context)})
        # Сообщение под кнопкой недоступно — править его даже не пытаемся.
        update.callback_query.edit_message_text.assert_not_awaited()

    async def test_topic_click_sends_card_when_message_is_unavailable(self):
        """Карточка темы уходит новым сообщением, если править нечего."""
        update = callback_update("t:1")
        context = callback_context(
            {
                "class_user": 7,
                "first_name": "Ученик",
                "topic_list": [dict(topic) for topic in TOPICS],
            }
        )
        with patch.object(topic_menu, "get_user", new=AsyncMock(return_value=None)):
            result = await topic_menu.pick_topic(update, context)

        self.assertEqual(result, MAIN_MENU)
        self.assertIn("Тема: § 2. Некоторые физические термины", " ".join(sent_texts(context)))
        callbacks = {button.callback_data for button in sent_buttons(context)}
        self.assertIn("mode:quiz:1", callbacks)
        self.assertIn("nav_back", callbacks)
        self.assertEqual(context.user_data["nav_stack"][-1]["screen"], nav.TOPIC)

    async def test_topic_list_none_falls_back_to_subjects(self):
        """topic_list=None (а не отсутствует) не должен ронять len()."""
        update = callback_update("t:1")
        context = callback_context({"topic_list": None, "topic_all": None})
        with (
            patch.object(topic_menu, "get_user", new=AsyncMock(return_value=None)),
            patch.object(
                topic_menu, "get_textbooks", new=AsyncMock(return_value=TEXTBOOKS)
            ),
            patch.object(
                topic_menu, "get_schedule_items", new=AsyncMock(return_value=[])
            ),
            patch.object(
                topic_menu, "get_first_name", new=AsyncMock(return_value="")
            ),
        ):
            result = await topic_menu.show_topic_screen(update, context, 1)

        self.assertEqual(result, MAIN_MENU)
        self.assertIn("tsubj:1", {button.callback_data for button in sent_buttons(context)})


    async def test_inaccessible_message_instance_sends_to_its_chat(self):
        """Настоящий InaccessibleMessage: экран уходит в тот же чат."""
        query = SimpleNamespace(
            data="t:1",
            message=InaccessibleMessage(chat=Chat(id=20, type="private"), message_id=5),
            from_user=SimpleNamespace(id=10),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(side_effect=TypeError(INACCESSIBLE)),
        )
        update = SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=10),
            effective_chat=None,
            effective_message=None,
        )
        context = callback_context(
            {
                "class_user": 7,
                "first_name": "Ученик",
                "topic_list": [dict(topic) for topic in TOPICS],
            }
        )
        with patch.object(topic_menu, "get_user", new=AsyncMock(return_value=None)):
            result = await topic_menu.pick_topic(update, context)

        self.assertEqual(result, MAIN_MENU)
        self.assertIn("Тема: § 2. Некоторые физические термины", " ".join(sent_texts(context)))
        first = context.bot.send_message.await_args_list[0]
        self.assertEqual(first.args[0], 20)


class NeighbourCallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_broken_tsubj_payload_opens_subjects(self):
        """tsubj без числа: показываем предметы, не разбираем None.split."""
        update = callback_update(None, query=inaccessible_query(None))
        context = callback_context()
        with (
            patch.object(topic_menu, "get_user", new=AsyncMock(return_value=None)),
            patch.object(
                topic_menu, "get_textbooks", new=AsyncMock(return_value=TEXTBOOKS)
            ),
            patch.object(
                topic_menu, "get_schedule_items", new=AsyncMock(return_value=[])
            ),
            patch.object(
                topic_menu, "get_first_name", new=AsyncMock(return_value="")
            ),
        ):
            result = await topic_menu.select_subject(update, context)

        self.assertEqual(result, MAIN_MENU)
        self.assertIn("tsubj:1", {button.callback_data for button in sent_buttons(context)})

    async def test_broken_tday_payload_shows_tomorrow(self):
        """tday без корректного значения — экран «Завтра», без исключения."""
        update = callback_update(None, query=inaccessible_query(None))
        context = callback_context({"topic_textbooks": TEXTBOOKS, "topic_schedule": []})
        with patch.object(topic_menu, "get_user", new=AsyncMock(return_value=None)):
            result = await topic_menu.select_day(update, context)

        self.assertEqual(result, MAIN_MENU)
        self.assertIn("поработаем сегодня", " ".join(sent_texts(context)))
        self.assertIn("tsubj:1", {button.callback_data for button in sent_buttons(context)})


class NavBackTests(unittest.IsolatedAsyncioTestCase):
    async def test_nav_back_empty_stack_without_message_shows_menu(self):
        """nav_back при пустом стеке и недоступном сообщении — меню, не TypeError."""
        update = callback_update("nav_back")
        context = callback_context()

        result = await nav.go_back(update, context)

        self.assertEqual(result, MAIN_MENU)
        self.assertTrue(
            any(text.startswith("Выберите, что вы хотите сделать") for text in sent_texts(context)),
            sent_texts(context),
        )
        self.assertEqual(context.user_data["nav_stack"], [{"screen": "menu"}])

    async def test_nav_back_edits_message_when_it_is_available(self):
        """Обычный callback по-прежнему правит сообщение, а не шлёт новое."""
        query = SimpleNamespace(
            data="nav_back",
            message=SimpleNamespace(message_id=5, id=5),
            from_user=SimpleNamespace(id=10),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        update = SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=10),
            effective_chat=SimpleNamespace(id=20),
            effective_message=SimpleNamespace(),
        )
        context = callback_context()

        result = await nav.go_back(update, context)

        self.assertEqual(result, MAIN_MENU)
        text = query.edit_message_text.await_args.kwargs.get("text")
        if text is None:
            text = query.edit_message_text.await_args.args[0]
        self.assertIn("Выберите, что вы хотите сделать", text)
        # send_message — только снятие старой reply-клавиатуры, экран не дублируется.
        self.assertIn("Меню ниже — кнопками в сообщении.", sent_texts(context))

    async def test_nav_back_survives_corrupted_stack(self):
        """Испорченный nav_stack не должен ронять «Назад»."""
        update = callback_update("nav_back")
        context = callback_context({"nav_stack": "мусор"})

        result = await nav.go_back(update, context)

        self.assertEqual(result, MAIN_MENU)
        self.assertIsInstance(context.user_data["nav_stack"], list)


if __name__ == "__main__":
    unittest.main()
