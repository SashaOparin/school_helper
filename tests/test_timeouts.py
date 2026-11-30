"""Ограничение времени ИИ-вызовов: ошибка модели не подвешивает режимы."""

import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram.error import NetworkError, TimedOut

from config.states import MAIN_MENU
from handlers import (
    gpt_handlers,
    topic_menu,
    trening_handlers,
    ui,
    victorina_handlers,
)

VALID_QUIZ = (
    '{"victorina": ['
    '{"question": "Вопрос 0", "answers": ["А", "Б", "В", "Г"], "correct_answer": "А"},'
    '{"question": "Вопрос 1", "answers": ["А", "Б", "В", "Г"], "correct_answer": "Б"},'
    '{"question": "Вопрос 2", "answers": ["А", "Б", "В", "Г"], "correct_answer": "В"},'
    '{"question": "Вопрос 3", "answers": ["А", "Б", "В", "Г"], "correct_answer": "Г"},'
    '{"question": "Вопрос 4", "answers": ["А", "Б", "В", "Г"], "correct_answer": "А"}'
    "]}"
)


def callback_update(data: str):
    """Update с callback-кнопки карточки темы."""
    query = SimpleNamespace(
        data=data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(id=5, message_id=5),
    )
    return SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(id=10),
        effective_message=SimpleNamespace(text=""),
    )


def bot_with_message(message_id: int = 99):
    """Бот, у которого служебные сообщения получают предсказуемый id."""
    return SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(id=message_id)),
        delete_message=AsyncMock(),
        edit_message_text=AsyncMock(),
    )


class LlmErrorFeedbackTests(unittest.IsolatedAsyncioTestCase):
    """Тайм-аут и LLMError дают текст про повтор и рабочие кнопки."""

    def assert_error_buttons(self, markup, retry_callback: str):
        rows = markup.inline_keyboard
        self.assertEqual(rows[0][0].text, "Повторить")
        self.assertEqual(rows[0][0].callback_data, retry_callback)
        self.assertEqual(rows[1][0].text, "В меню")
        self.assertEqual(rows[1][0].callback_data, "main_menu")

    async def test_quiz_timeout_removes_placeholder_and_offers_retry(self):
        """Викторина: тайм-аут не всплывает, тема предлагает повторить."""
        update = callback_update("mode:quiz:0")
        context = SimpleNamespace(
            user_data={"class_user": 7, "topic_title": "Тема 1"},
            bot=bot_with_message(),
        )
        with (
            patch.object(
                victorina_handlers,
                "get_victorina",
                new=AsyncMock(return_value=None),
            ),
            patch.object(
                victorina_handlers,
                "get_topic_context",
                new=AsyncMock(return_value=""),
            ),
            patch.object(
                victorina_handlers.llm,
                "ask",
                new=AsyncMock(side_effect=asyncio.TimeoutError),
            ),
        ):
            result = await victorina_handlers.victor_asver(update, context)

        self.assertEqual(result, MAIN_MENU)
        context.bot.delete_message.assert_awaited_once_with(
            chat_id=10, message_id=99
        )
        sent = context.bot.send_message.await_args
        self.assertEqual(sent.kwargs["text"], victorina_handlers.LLM_ERROR_TEXT)
        self.assert_error_buttons(sent.kwargs["reply_markup"], "mode:quiz:0")

    async def test_quiz_llm_error_is_reported_the_same_way(self):
        """Викторина: LLMError обрабатывается так же, как тайм-аут."""
        update = callback_update("mode:quiz:0")
        context = SimpleNamespace(
            user_data={"class_user": 7, "topic_title": "Тема 1"},
            bot=bot_with_message(),
        )
        with (
            patch.object(
                victorina_handlers,
                "get_victorina",
                new=AsyncMock(return_value=None),
            ),
            patch.object(
                victorina_handlers,
                "get_topic_context",
                new=AsyncMock(return_value=""),
            ),
            patch.object(
                victorina_handlers.llm,
                "ask",
                new=AsyncMock(
                    side_effect=victorina_handlers.llm.LLMError("сеть")
                ),
            ),
        ):
            result = await victorina_handlers.victor_asver(update, context)

        self.assertEqual(result, MAIN_MENU)
        context.bot.delete_message.assert_awaited_once_with(
            chat_id=10, message_id=99
        )
        sent = context.bot.send_message.await_args
        self.assertEqual(sent.kwargs["text"], victorina_handlers.LLM_ERROR_TEXT)
        self.assert_error_buttons(sent.kwargs["reply_markup"], "mode:quiz:0")

    async def test_control_timeout_removes_placeholder_and_offers_retry(self):
        """Контрольная: тайм-аут первого запроса не оставляет «Создаю вопросы»."""
        update = callback_update("mode:ktrl:0")
        context = SimpleNamespace(
            user_data={"class_user": 7, "topic_title": "Тема 1"},
            bot=bot_with_message(),
        )
        ask = AsyncMock(side_effect=asyncio.TimeoutError)
        with (
            patch.object(
                trening_handlers,
                "get_topic_context",
                new=AsyncMock(return_value=""),
            ),
            patch.object(trening_handlers.llm, "ask", new=ask),
        ):
            result = await trening_handlers.hp_kontrol(update, context)

        self.assertEqual(result, MAIN_MENU)
        self.assertEqual(ask.await_count, 1)
        context.bot.delete_message.assert_awaited_once_with(
            chat_id=10, message_id=99
        )
        sent = context.bot.send_message.await_args
        self.assertEqual(sent.kwargs["text"], victorina_handlers.LLM_ERROR_TEXT)
        self.assert_error_buttons(sent.kwargs["reply_markup"], "mode:ktrl:0")

    async def test_control_answers_llm_error_removes_second_placeholder(self):
        """Контрольная: ошибка на ответах убирает «Создаю ответы»."""
        update = callback_update("mode:ktrl:0")
        context = SimpleNamespace(
            user_data={"class_user": 7, "topic_title": "Тема 1"},
            bot=bot_with_message(),
        )
        ask = AsyncMock(
            side_effect=[
                "Вопрос 1;Вопрос 2",
                trening_handlers.llm.LLMError("сеть"),
            ]
        )
        with (
            patch.object(
                trening_handlers,
                "get_topic_context",
                new=AsyncMock(return_value=""),
            ),
            patch.object(trening_handlers.llm, "ask", new=ask),
        ):
            result = await trening_handlers.hp_kontrol(update, context)

        self.assertEqual(result, MAIN_MENU)
        self.assertEqual(ask.await_count, 2)
        context.bot.delete_message.assert_awaited_once_with(
            chat_id=10, message_id=99
        )
        sent = context.bot.send_message.await_args
        self.assertEqual(sent.kwargs["text"], victorina_handlers.LLM_ERROR_TEXT)
        self.assert_error_buttons(sent.kwargs["reply_markup"], "mode:ktrl:0")

    async def test_summary_timeout_edits_screen_and_offers_retry(self):
        """Пересказ: тайм-аут заменяет экран ошибкой с повтором режима."""
        update = callback_update("mode:sum:0")
        context = SimpleNamespace(
            user_data={"topic_title": "Тема 1"},
            bot=bot_with_message(),
        )
        with (
            patch.object(
                topic_menu,
                "get_topic_context",
                new=AsyncMock(return_value="Текст главы"),
            ),
            patch.object(
                topic_menu.llm,
                "ask",
                new=AsyncMock(side_effect=asyncio.TimeoutError),
            ),
        ):
            result = await topic_menu.send_summary(
                update, context, {"title": "Тема 1"}
            )

        self.assertEqual(result, MAIN_MENU)
        edited = update.callback_query.edit_message_text.await_args
        self.assertEqual(edited.args[0], victorina_handlers.LLM_ERROR_TEXT)
        self.assert_error_buttons(edited.kwargs["reply_markup"], "mode:sum:0")

    async def test_assistant_timeout_edits_waiting_message(self):
        """Ассистент: тайм-аут заменяет «Ушёл за ответом» и не пишет историю."""
        context = SimpleNamespace(
            user_data={"class_user": 7, "topic_title": "Тема 1"},
            bot=bot_with_message(),
        )
        with (
            patch.object(
                gpt_handlers,
                "get_topic_context",
                new=AsyncMock(return_value=""),
            ),
            patch.object(
                gpt_handlers.llm,
                "ask",
                new=AsyncMock(side_effect=asyncio.TimeoutError),
            ),
        ):
            await gpt_handlers.generate_and_send_answer(
                context,
                chat_id=10,
                message_id=55,
                m_text="Что такое сила?",
                user_id=42,
                retry_callback="mode:ask:0",
            )

        edited = context.bot.edit_message_text.await_args
        self.assertEqual(edited.kwargs["text"], victorina_handlers.LLM_ERROR_TEXT)
        self.assert_error_buttons(edited.kwargs["reply_markup"], "mode:ask:0")
        self.assertNotIn("message_history", context.user_data)


async def slow_ask(*args, **kwargs):
    """Модель «висит»: тест не должен ждать её настоящие 90 секунд."""
    await asyncio.sleep(2)
    return VALID_QUIZ


class UiNetworkTests(unittest.IsolatedAsyncioTestCase):
    """Сеть упала: ответ на callback и правка экрана не бросают исключений."""

    def make_query(self, *, answer=None, edit=None):
        return SimpleNamespace(
            answer=AsyncMock(side_effect=answer),
            edit_message_text=AsyncMock(side_effect=edit),
            message=SimpleNamespace(
                id=7, reply_text=AsyncMock(return_value=SimpleNamespace(message_id=8))
            ),
        )

    async def test_safe_answer_swallows_network_error(self):
        query = self.make_query(answer=NetworkError("Malformed reply"))

        self.assertFalse(await ui.safe_answer(query))

    async def test_safe_answer_swallows_timed_out(self):
        query = self.make_query(answer=TimedOut())

        self.assertFalse(await ui.safe_answer(query, "Готово"))

    async def test_safe_edit_swallows_network_error(self):
        query = self.make_query(edit=NetworkError("Malformed reply"))

        self.assertIsNone(await ui.safe_edit(query, "Экран"))

        query.edit_message_text.assert_awaited_once()

    async def test_pending_topics_survive_network_error(self):
        """Экран «Непройденные темы» не падает, когда сеть подвела answer()."""
        query = self.make_query(
            answer=NetworkError("Malformed reply"),
            edit=NetworkError("Malformed reply"),
        )
        update = SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=10),
            effective_chat=SimpleNamespace(id=20),
        )
        context = SimpleNamespace(
            user_data={}, bot=SimpleNamespace(send_message=AsyncMock())
        )
        with patch.object(
            topic_menu, "get_topics_with_progress", new=AsyncMock(return_value=[])
        ), patch.object(
            topic_menu, "get_textbooks", new=AsyncMock(return_value=[])
        ):
            result = await topic_menu.show_pending_topics(update, context)

        self.assertEqual(result, MAIN_MENU)
        # Обработчик дошёл до отрисовки, а не умер на answer(): правка была.
        self.assertEqual(query.edit_message_text.await_count, 1)


class HangingModelTests(unittest.IsolatedAsyncioTestCase):
    """Зависшая модель укладывается в тайм-аут и объясняет ученику, что делать."""

    def test_default_budget_is_ninety_seconds(self):
        """Рабочий тайм-аут — 90 с во всех трёх модулях режимов."""
        self.assertEqual(victorina_handlers.LLM_TIMEOUT_SECONDS, 90)
        self.assertEqual(trening_handlers.LLM_TIMEOUT_SECONDS, 90)
        self.assertEqual(topic_menu.LLM_TIMEOUT_SECONDS, 90)

    def assert_error_screen(self, text, markup, retry_callback):
        self.assertEqual(text, victorina_handlers.LLM_ERROR_TEXT)
        rows = markup.inline_keyboard
        self.assertEqual(rows[0][0].text, "Повторить")
        self.assertEqual(rows[0][0].callback_data, retry_callback)
        self.assertEqual(rows[1][0].text, "В меню")
        self.assertEqual(rows[1][0].callback_data, "main_menu")

    async def test_quiz_hanging_model_answers_with_shorter_timeout(self):
        """Викторина: модель висит — через timeout приходит «Повторить»."""
        update = callback_update("mode:quiz:0")
        context = SimpleNamespace(
            user_data={"class_user": 7, "topic_title": "Тема 1"},
            bot=bot_with_message(),
        )
        started = time.perf_counter()
        with (
            patch.object(victorina_handlers, "LLM_TIMEOUT_SECONDS", 0.3),
            patch.object(
                victorina_handlers, "get_victorina", new=AsyncMock(return_value=None)
            ),
            patch.object(
                victorina_handlers,
                "get_topic_context",
                new=AsyncMock(return_value=""),
            ),
            patch.object(
                victorina_handlers.llm, "ask", new=AsyncMock(side_effect=slow_ask)
            ),
        ):
            result = await victorina_handlers.victor_asver(update, context)
        elapsed = time.perf_counter() - started

        self.assertLess(elapsed, 1.0)
        self.assertEqual(result, MAIN_MENU)
        context.bot.delete_message.assert_awaited_once_with(
            chat_id=10, message_id=99
        )
        sent = context.bot.send_message.await_args
        self.assert_error_screen(
            sent.kwargs["text"], sent.kwargs["reply_markup"], "mode:quiz:0"
        )

    async def test_quiz_textbook_context_hang_is_bounded(self):
        """Контекст учебника тоже ходит в модель: его ожидание ограничено."""
        update = callback_update("mode:quiz:0")
        context = SimpleNamespace(
            user_data={"class_user": 7, "topic_title": "Тема 1"},
            bot=bot_with_message(),
        )
        started = time.perf_counter()
        with (
            patch.object(victorina_handlers, "CONTEXT_TIMEOUT_SECONDS", 0.2),
            patch.object(
                victorina_handlers, "get_victorina", new=AsyncMock(return_value=None)
            ),
            patch.object(
                victorina_handlers,
                "get_topic_context",
                new=AsyncMock(side_effect=slow_ask),
            ),
            patch.object(
                victorina_handlers, "create_victorina", new=AsyncMock()
            ),
            patch.object(
                victorina_handlers.llm,
                "ask",
                new=AsyncMock(return_value=VALID_QUIZ),
            ),
        ):
            result = await victorina_handlers.victor_asver(update, context)
        elapsed = time.perf_counter() - started

        self.assertLess(elapsed, 1.0)
        self.assertEqual(result, victorina_handlers.GET_VICTOR_ANSWER)
        first_question = context.bot.send_message.await_args_list[-1]
        self.assertEqual(first_question.kwargs["text"], "Вопрос 0")

    async def test_control_second_call_has_its_own_timeout(self):
        """Контрольная: вопросы пришли, ответы зависли — тоже тайм-аут."""
        update = callback_update("mode:ktrl:0")
        context = SimpleNamespace(
            user_data={"class_user": 7, "topic_title": "Тема 1"},
            bot=bot_with_message(),
        )
        started = time.perf_counter()
        calls = {"n": 0}

        async def ask(*args, **kwargs):
            """Первые вопросы — сразу, ответы — «висят» до тайм-аута."""
            calls["n"] += 1
            if calls["n"] == 1:
                return "Вопрос 1;Вопрос 2"
            await asyncio.sleep(2)
            return VALID_QUIZ

        with (
            patch.object(trening_handlers, "LLM_TIMEOUT_SECONDS", 0.3),
            patch.object(
                trening_handlers,
                "get_topic_context",
                new=AsyncMock(return_value=""),
            ),
            patch.object(
                trening_handlers.llm, "ask", new=AsyncMock(side_effect=ask)
            ),
        ):
            result = await trening_handlers.hp_kontrol(update, context)
        elapsed = time.perf_counter() - started

        self.assertLess(elapsed, 1.0)
        self.assertEqual(result, trening_handlers.MAIN_MENU)
        sent = context.bot.send_message.await_args
        self.assert_error_screen(
            sent.kwargs["text"], sent.kwargs["reply_markup"], "mode:ktrl:0"
        )

    async def test_summary_textbook_context_hang_is_bounded(self):
        """Пересказ: зависший контекст главы не держит экран."""
        update = callback_update("mode:sum:0")
        context = SimpleNamespace(
            user_data={"topic_title": "Тема 1"},
            bot=bot_with_message(),
        )
        started = time.perf_counter()
        with (
            patch.object(topic_menu, "LLM_TIMEOUT_SECONDS", 0.3),
            patch.object(
                topic_menu,
                "get_topic_context",
                new=AsyncMock(side_effect=slow_ask),
            ),
        ):
            result = await topic_menu.send_summary(
                update, context, {"title": "Тема 1"}
            )
        elapsed = time.perf_counter() - started

        self.assertLess(elapsed, 1.0)
        self.assertEqual(result, MAIN_MENU)
        edited = update.callback_query.edit_message_text.await_args
        self.assertEqual(edited.args[0], topic_menu.NO_CHAPTER_TEXT)


if __name__ == "__main__":
    unittest.main()
