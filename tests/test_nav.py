"""Проверки стека навигации и кнопки «Назад» без Telegram и внешних API."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram import InlineKeyboardMarkup

from config.states import MAIN_MENU
from handlers import main_menu_handlers, nav, topic_menu, victorina_handlers


TEXTBOOKS = [{"id": 1, "subject": "Математика", "title": "Алгебра"}]
TOPICS = [
    {"id": 11, "title": "Тема 1", "done": False},
    {"id": 12, "title": "Тема 2", "done": False},
]


def callback_update(data="nav_back"):
    query = SimpleNamespace(
        data=data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(message_id=5, id=5),
    )
    return SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=10),
        effective_chat=SimpleNamespace(id=20),
    )


def callback_context():
    return SimpleNamespace(
        user_data={},
        job_queue=None,
        bot=SimpleNamespace(send_message=AsyncMock()),
    )


def last_text(update):
    call = update.callback_query.edit_message_text.await_args
    if call is None:
        return ""
    return call.kwargs.get("text") or (call.args[0] if call.args else "")


def last_buttons(update):
    call = update.callback_query.edit_message_text.await_args
    markup = call.kwargs.get("reply_markup")
    if markup is None and len(call.args) > 1:
        markup = call.args[1]
    return [button for row in markup.inline_keyboard for button in row]


def prepare_topic_data(context):
    context.user_data.update(
        {
            "topic_textbooks": list(TEXTBOOKS),
            "topic_schedule": [],
            "topic_textbook_id": 1,
            "topic_textbook": "Алгебра",
            "topic_all": [dict(topic) for topic in TOPICS],
            "topic_list": [dict(topic) for topic in TOPICS],
            "topic_title": "Тема 2",
        }
    )


class StackTests(unittest.TestCase):
    def test_push_pop_returns_levels_in_reverse_order(self):
        update = callback_update()
        context = callback_context()
        nav.push(update, context, nav.MENU)
        nav.push(update, context, nav.SUBJECTS)
        nav.push(update, context, nav.TOPICS, textbook_id=1)
        nav.push(update, context, nav.TOPIC, topic_index=1)
        nav.push(update, context, nav.MODE, mode="quiz")

        self.assertEqual(
            [nav.pop(update, context)["screen"] for _ in range(5)],
            ["mode", "topic", "topics", "subjects", "menu"],
        )

    def test_pop_empty_stack_returns_none(self):
        self.assertIsNone(nav.pop(callback_update(), callback_context()))

    def test_push_replaces_deeper_levels(self):
        update = callback_update()
        context = callback_context()
        nav.push(update, context, nav.MENU)
        nav.push(update, context, nav.SUBJECTS)
        nav.push(update, context, nav.TOPICS, textbook_id=1)
        nav.push(update, context, nav.TOPIC, topic_index=0)
        nav.push(update, context, nav.TOPICS, textbook_id=1)

        self.assertEqual(
            context.user_data["nav_stack"],
            [
                {"screen": "menu"},
                {"screen": "subjects"},
                {"screen": "topics", "textbook_id": 1},
            ],
        )


class GoBackTests(unittest.IsolatedAsyncioTestCase):
    async def test_go_back_walks_topic_topics_subjects_menu(self):
        update = callback_update()
        context = callback_context()
        prepare_topic_data(context)
        for screen, params in (
            (nav.MENU, {}),
            (nav.SUBJECTS, {}),
            (nav.TOPICS, {"textbook_id": 1}),
            (nav.TOPIC, {"topic_index": 1, "topic_id": 12}),
            (nav.MODE, {"mode": "quiz"}),
        ):
            nav.push(update, context, screen, **params)

        result = await nav.go_back(update, context)
        self.assertEqual(result, MAIN_MENU)
        self.assertIn("Тема: Тема 2", last_text(update))
        self.assertEqual(context.user_data["topic_title"], "Тема 2")
        self.assertTrue(
            any(button.callback_data == "mode:quiz:1" for button in last_buttons(update))
        )

        await nav.go_back(update, context)
        self.assertIn("Непройденные темы", last_text(update))
        self.assertEqual(context.user_data["topic_title"], "Тема 2")

        await nav.go_back(update, context)
        self.assertIn("Выберите предмет", last_text(update))
        self.assertTrue(
            any(button.callback_data == "tsubj:1" for button in last_buttons(update))
        )
        self.assertEqual(context.user_data["topic_title"], "Тема 2")

        await nav.go_back(update, context)
        self.assertIn("Выберите, что вы хотите сделать", last_text(update))
        self.assertEqual(context.user_data["topic_title"], "Тема 2")
        self.assertEqual(context.user_data["nav_stack"], [{"screen": "menu"}])

    async def test_go_back_on_empty_stack_shows_menu(self):
        update = callback_update()
        context = callback_context()

        result = await nav.go_back(update, context)

        self.assertEqual(result, MAIN_MENU)
        self.assertIn("Выберите, что вы хотите сделать", last_text(update))
        self.assertEqual(context.user_data["nav_stack"], [{"screen": "menu"}])

    async def test_topic_screen_has_back_and_menu_buttons(self):
        update = callback_update("t:1")
        context = callback_context()
        prepare_topic_data(context)

        result = await topic_menu.pick_topic(update, context)

        self.assertEqual(result, MAIN_MENU)
        callbacks = {button.callback_data for button in last_buttons(update)}
        self.assertIn("nav_back", callbacks)
        self.assertIn("main_menu", callbacks)
        self.assertIn("mode:quiz:1", callbacks)
        self.assertEqual(context.user_data["nav_stack"][-1]["screen"], nav.TOPIC)

    async def test_subjects_screen_has_one_button_to_the_main_menu(self):
        update = callback_update("topic_start")
        context = callback_context()
        with (
            patch.object(
                topic_menu, "get_textbooks", new=AsyncMock(return_value=TEXTBOOKS)
            ),
            patch.object(
                topic_menu, "get_schedule_items", new=AsyncMock(return_value=[])
            ),
        ):
            result = await topic_menu.open_topics(update, context)

        self.assertEqual(result, MAIN_MENU)
        callbacks = [button.callback_data for button in last_buttons(update)]
        self.assertNotIn("nav_back", callbacks)
        self.assertIn("main_menu", callbacks)
        self.assertEqual(context.user_data["nav_stack"][-1]["screen"], nav.SUBJECTS)

    async def test_victorina_back_delegates_to_go_back(self):
        update = callback_update("back")
        context = callback_context()
        with patch.object(
            victorina_handlers, "go_back", new=AsyncMock(return_value=MAIN_MENU)
        ) as go_back:
            result = await victorina_handlers.back(update, context)

        self.assertEqual(result, MAIN_MENU)
        go_back.assert_awaited_once_with(update, context)

    async def test_full_flow_subjects_topic_assistant_and_back(self):
        update = callback_update("topic_start")
        context = callback_context()
        with (
            patch.object(
                topic_menu, "get_textbooks", new=AsyncMock(return_value=TEXTBOOKS)
            ),
            patch.object(
                topic_menu, "get_schedule_items", new=AsyncMock(return_value=[])
            ),
            patch.object(
                topic_menu,
                "get_topics_with_progress",
                new=AsyncMock(return_value=[dict(topic) for topic in TOPICS]),
            ),
        ):
            await topic_menu.open_topics(update, context)
            update.callback_query.data = "tsubj:1"
            await topic_menu.select_subject(update, context)
            update.callback_query.data = "t:1"
            await topic_menu.pick_topic(update, context)
            update.callback_query.data = "mode:ask:1"
            result = await topic_menu.run_mode(update, context)

            self.assertEqual(result, topic_menu.GPT)
            self.assertEqual(context.user_data["topic_title"], "Тема 2")
            self.assertEqual(
                [entry["screen"] for entry in context.user_data["nav_stack"]],
                ["subjects", "topics", "topic", "mode"],
            )

            update.callback_query.data = "nav_back"
            await nav.go_back(update, context)
            self.assertIn("Тема: Тема 2", last_text(update))
            self.assertEqual(context.user_data["topic_title"], "Тема 2")

            await nav.go_back(update, context)
            self.assertIn("Непройденные темы", last_text(update))
            self.assertEqual(context.user_data["topic_title"], "Тема 2")

            await nav.go_back(update, context)
            self.assertIn("Выберите предмет", last_text(update))

            await nav.go_back(update, context)
            self.assertIn("Выберите, что вы хотите сделать", last_text(update))
            self.assertEqual(context.user_data["topic_title"], "Тема 2")

    async def test_quiz_result_has_repeat_and_back_buttons(self):
        update = callback_update("v:4:0.")
        context = callback_context()
        questions = [
            {
                "question": f"Вопрос {number}",
                "answers": ["А", "Б", "В", "Г"],
                "correct_answer": "А",
            }
            for number in range(5)
        ]
        context.user_data.update(
            {
                "question_list": questions,
                "num_quest": 4,
                "win": 4,
                "wrong_answers": [],
                "nav_stack": [
                    {"screen": nav.TOPIC, "topic_index": 0},
                    {"screen": nav.MODE, "mode": "quiz"},
                ],
            }
        )

        result = await victorina_handlers.get_ansver(update, context)

        self.assertEqual(result, victorina_handlers.GET_VICTOR_ANSWER)
        callbacks = [button.callback_data for button in last_buttons(update)]
        self.assertIn("victor_again", callbacks)
        self.assertIn("nav_back", callbacks)
        self.assertIn("main_menu", callbacks)

    async def test_fallback_menu_is_inline(self):
        update = SimpleNamespace(
            callback_query=None,
            effective_chat=SimpleNamespace(id=20),
        )
        context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))

        result = await main_menu_handlers.fallback_menu(update, context)

        self.assertEqual(result, MAIN_MENU)
        sent = context.bot.send_message.await_args.kwargs
        self.assertIsInstance(sent["reply_markup"], InlineKeyboardMarkup)
        callbacks = [
            button.callback_data
            for row in sent["reply_markup"].inline_keyboard
            for button in row
        ]
        self.assertIn("topic_start", callbacks)
        self.assertIn("settings_menu", callbacks)


if __name__ == "__main__":
    unittest.main()
