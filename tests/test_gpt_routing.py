"""Маршрутизация ассистента и коротких просьб по теме.

Проверяем настоящую сборку обработчиков из ``main_tg``: текст в состоянии
GPT обязан доходить до ``ask_gpt``, а глобальное меню-заглушка — не
срабатывать вторым сообщением. Модель и Telegram подменены моками.
"""

import json
import unittest
import warnings
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram import Update
from telegram.ext import ApplicationBuilder
from telegram.warnings import PTBUserWarning

from config.states import (
    BOOK_PDF,
    BOOK_TOC,
    EDITING_DESC,
    GET_CLASS,
    GET_KONTROL_ANSWER,
    GET_VICTOR_ANSWER,
    GPT,
    MAIN_MENU,
    SETTINGS,
    SUBJECTS_SETUP,
    TEMPLES,
)
from handlers import gpt_handlers, topic_menu, trening_handlers, victorina_handlers

import main_tg

warnings.filterwarnings("ignore", category=PTBUserWarning)


def text_update(text):
    return SimpleNamespace(
        callback_query=None,
        effective_message=SimpleNamespace(text=text),
        effective_user=SimpleNamespace(id=10),
        effective_chat=SimpleNamespace(id=20),
    )


def text_context(user_data=None):
    return SimpleNamespace(
        user_data=dict(user_data or {}),
        bot=SimpleNamespace(send_message=AsyncMock()),
    )


class IntentTests(unittest.TestCase):
    """Короткие фразы распознаются до вызова модели."""

    def test_summary_and_solve_phrases_are_recognized(self):
        cases = {
            "перескажи кратко": "summary",
            "Перескажи": "summary",
            "кратко": "summary",
            "о чём глава": "summary",
            "о чем эта глава": "summary",
            "реши": "solve",
            "решение задачи": "solve",
            "помоги с задачей": "solve",
            "дай решение первой задачи": "solve",
            "что такое молекула": None,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(gpt_handlers.topic_request_kind(text), expected)


class SummaryPhraseTests(unittest.IsolatedAsyncioTestCase):
    """«Перескажи кратко» идёт тем же кодом, что и mode:sum."""

    async def test_summary_phrase_with_topic_uses_chapter_and_model(self):
        chapter = "Молекулы непрерывно движутся и взаимодействуют."
        answer = "1. Вещество состоит из молекул.\n2. Молекулы движутся."
        context = text_context({"topic_title": "Тема 1"})
        with (
            patch.object(
                topic_menu, "get_topic_context", new=AsyncMock(return_value=chapter)
            ) as get_context,
            patch.object(topic_menu.llm, "ask", new=AsyncMock(return_value=answer)) as ask,
        ):
            result = await gpt_handlers.handle_topic_text(
                text_update("перескажи кратко"), context
            )

        self.assertEqual(result, MAIN_MENU)
        get_context.assert_awaited_once_with(10, "Тема 1")
        ask.assert_awaited_once()
        self.assertEqual(ask.await_args.kwargs["user"], chapter)
        sent = context.bot.send_message.await_args.args[1]
        self.assertEqual(sent, answer)
        self.assertLessEqual(len(sent), 900)

    async def test_summary_phrase_without_topic_opens_topic_picker(self):
        context = text_context()
        with patch.object(
            topic_menu, "open_topics", new=AsyncMock(return_value=MAIN_MENU)
        ) as open_topics:
            result = await gpt_handlers.handle_topic_text(text_update("кратко"), context)

        self.assertEqual(result, MAIN_MENU)
        open_topics.assert_awaited_once()


class SolvePhraseTests(unittest.IsolatedAsyncioTestCase):
    """«Реши задачу» — ответ ассистента с опорой на главу."""

    async def test_solve_phrase_with_topic_routes_to_ask_gpt(self):
        context = text_context({"topic_title": "Тема 1", "class_user": 7})
        with patch.object(
            gpt_handlers, "ask_gpt", new=AsyncMock(return_value=GPT)
        ) as ask_gpt:
            result = await gpt_handlers.handle_topic_text(
                text_update("дай решение первой задачи"), context
            )

        self.assertEqual(result, GPT)
        ask_gpt.assert_awaited_once()

    async def test_solve_prompt_contains_topic_title_and_chapter(self):
        context = text_context({"topic_title": "Тема 1", "class_user": 7})
        context.bot = SimpleNamespace(
            send_message=AsyncMock(), edit_message_text=AsyncMock()
        )
        chapter = "Сила равна произведению массы на ускорение."
        with (
            patch.object(
                gpt_handlers, "get_topic_context", new=AsyncMock(return_value=chapter)
            ) as get_context,
            patch.object(
                gpt_handlers.llm, "ask", new=AsyncMock(return_value="1. F = m · a")
            ) as ask,
        ):
            await gpt_handlers.generate_and_send_answer(
                context, 20, 5, "реши задачу", user_id=10
            )

        get_context.assert_awaited_once_with(10, "Тема 1")
        system_prompt = ask.await_args.args[0]
        user_prompt = ask.await_args.args[1]
        self.assertIn("Тема 1", system_prompt)
        self.assertIn(chapter, system_prompt)
        self.assertIn("реши задачу", user_prompt)

    async def test_solve_phrase_without_topic_opens_topic_picker(self):
        context = text_context()
        with patch.object(
            topic_menu, "open_topics", new=AsyncMock(return_value=MAIN_MENU)
        ) as open_topics:
            result = await gpt_handlers.handle_topic_text(
                text_update("помоги с задачей"), context
            )

        self.assertEqual(result, MAIN_MENU)
        open_topics.assert_awaited_once()


class ModeContentTests(unittest.IsolatedAsyncioTestCase):
    """Что именно отправляют режимы викторины и контрольной (без сети)."""

    def callback_update(self):
        query = SimpleNamespace(
            data="mode:quiz:0",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
            message=SimpleNamespace(id=5, message_id=5),
        )
        return SimpleNamespace(
            callback_query=query,
            effective_user=SimpleNamespace(id=10),
            effective_chat=SimpleNamespace(id=20),
            effective_message=SimpleNamespace(text=""),
        )

    async def test_quiz_mode_sends_five_questions_with_options(self):
        questions = [
            {
                "question": f"Вопрос {number}",
                "answers": ["А", "Б", "В", "Г"],
                "correct_answer": "А",
            }
            for number in range(5)
        ]
        model_answer = json.dumps({"victorina": questions}, ensure_ascii=False)
        context = SimpleNamespace(
            user_data={"topic_title": "Тема 1", "class_user": 7},
            bot=SimpleNamespace(send_message=AsyncMock(), delete_message=AsyncMock()),
        )
        with (
            patch.object(
                victorina_handlers, "get_victorina", new=AsyncMock(return_value=None)
            ),
            patch.object(
                victorina_handlers, "get_topic_context", new=AsyncMock(return_value="")
            ),
            patch.object(
                victorina_handlers.llm, "ask", new=AsyncMock(return_value=model_answer)
            ),
            patch.object(victorina_handlers, "create_victorina", new=AsyncMock()),
        ):
            result = await victorina_handlers.victor_asver(
                self.callback_update(), context
            )

        self.assertEqual(result, GET_VICTOR_ANSWER)
        sent = context.bot.send_message.await_args
        self.assertEqual(sent.kwargs["text"], "Вопрос 0")
        self.assertEqual(len(sent.kwargs["reply_markup"].inline_keyboard), 4)

    async def test_kontrol_mode_sends_questions_and_answers(self):
        context = SimpleNamespace(
            user_data={"topic_title": "Тема 1", "class_user": 7},
            bot=SimpleNamespace(send_message=AsyncMock()),
        )
        # Один вызов модели: вопросы и ответы приходят одним JSON.
        payload = (
            '{"items":[{"q":"Вопрос 1","a":"Ответ 1"},'
            '{"q":"Вопрос 2","a":"Ответ 2"}]}'
        )
        ask = AsyncMock(return_value=payload)
        with (
            patch.object(
                trening_handlers, "get_topic_context", new=AsyncMock(return_value="")
            ),
            patch.object(trening_handlers.llm, "ask", new=ask),
        ):
            result = await trening_handlers.hp_kontrol(
                self.callback_update(), context
            )

        self.assertEqual(result, GET_KONTROL_ANSWER)
        ask.assert_awaited_once()
        texts = [call.kwargs["text"] for call in context.bot.send_message.await_args_list]
        self.assertIn("Вот вопросы для контрольной", texts[1])
        self.assertIn("Вопрос 1", texts[1])
        self.assertTrue(texts[2].startswith("Ответы по которым"))
        self.assertIn("tg-spoiler", texts[2])

    async def test_mode_restores_class_from_db_after_restart(self):
        update = self.callback_update()
        update.callback_query.data = "mode:ask:0"
        context = SimpleNamespace(
            user_data={"topic_list": [{"id": 1, "title": "Тема 1"}]},
            bot=SimpleNamespace(send_message=AsyncMock()),
        )
        with (
            patch.object(
                topic_menu, "get_user", new=AsyncMock(return_value={"class": 7})
            ),
            patch.object(topic_menu, "_safe_edit", new=AsyncMock()),
        ):
            result = await topic_menu.run_mode(update, context)

        self.assertEqual(result, GPT)
        self.assertEqual(context.user_data["class_user"], 7)

    async def test_tshow_todo_returns_pending_topics_screen(self):
        update = self.callback_update()
        update.callback_query.data = "tshow:todo"
        context = SimpleNamespace(
            user_data={
                "topic_all": [
                    {"id": 1, "title": "Тема 1", "done": True},
                    {"id": 2, "title": "Тема 2", "done": False},
                ],
                "topic_textbook": "Алгебра",
            },
            bot=SimpleNamespace(send_message=AsyncMock()),
        )

        result = await topic_menu.show_pending_topics(update, context)

        self.assertEqual(result, MAIN_MENU)
        text = update.callback_query.edit_message_text.await_args.args[0]
        self.assertIn("Непройденные темы: 1", text)
        markup = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
        buttons = [button.text for row in markup.inline_keyboard for button in row]
        self.assertIn("Тема 2", buttons)


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    """Настоящая сборка main_tg: группы handler'ов и состояния диалога."""

    async def asyncSetUp(self):
        self.counter = 0
        self.bot_patches = [
            patch("telegram.ext.ExtBot.send_message", AsyncMock()),
            patch("telegram.ext.ExtBot.edit_message_text", AsyncMock()),
            patch("telegram.ext.ExtBot.answer_callback_query", AsyncMock()),
            patch("telegram.ext.ExtBot.delete_message", AsyncMock()),
        ]
        for patcher in self.bot_patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def build_app(self):
        app = ApplicationBuilder().token("123456:ABCDEF").build()
        app._initialized = True
        return app

    def prepare_topic(self, app):
        app._user_data[10] = {
            "class_user": 7,
            "topic_title": "Тема 1",
            "topic_list": [{"id": 1, "title": "Тема 1"}],
        }

    def message_update(self, bot, text):
        self.counter += 1
        return Update.de_json(
            {
                "update_id": self.counter,
                "message": {
                    "message_id": self.counter,
                    "date": 1700000000,
                    "chat": {"id": 20, "type": "private"},
                    "from": {"id": 10, "is_bot": False, "first_name": "U"},
                    "text": text,
                },
            },
            bot,
        )

    def callback_update(self, bot, data):
        self.counter += 1
        return Update.de_json(
            {
                "update_id": self.counter,
                "callback_query": {
                    "id": f"cb{self.counter}",
                    "chat_instance": "ci",
                    "from": {"id": 10, "is_bot": False, "first_name": "U"},
                    "data": data,
                    "message": {
                        "message_id": 100 + self.counter,
                        "date": 1700000000,
                        "chat": {"id": 20, "type": "private"},
                        "from": {"id": 10, "is_bot": False, "first_name": "U"},
                        "text": "Тема: Тема 1\n\nЧто делаем?",
                    },
                },
            },
            bot,
        )

    async def test_text_in_gpt_state_reaches_ask_gpt_not_fallback(self):
        ask_gpt = AsyncMock(return_value=GPT)
        fallback = AsyncMock(return_value=MAIN_MENU)
        with (
            patch.object(main_tg, "ask_gpt", ask_gpt),
            patch.object(main_tg, "fallback_menu", fallback),
        ):
            app = self.build_app()
            conv = main_tg.register_handlers(app)
            self.prepare_topic(app)
            conv._conversations[(20, 10)] = GPT

            await app.process_update(self.message_update(app.bot, "Что такое молекула?"))

        ask_gpt.assert_awaited_once()
        self.assertEqual(ask_gpt.await_args.args[0].effective_message.text, "Что такое молекула?")
        fallback.assert_not_awaited()
        self.assertEqual(conv._conversations.get((20, 10)), GPT)

    async def test_mode_ask_from_cold_state_enters_gpt(self):
        with (
            patch.object(main_tg, "ask_gpt", AsyncMock(return_value=GPT)),
            patch.object(main_tg, "fallback_menu", AsyncMock(return_value=MAIN_MENU)),
        ):
            app = self.build_app()
            conv = main_tg.register_handlers(app)
            self.prepare_topic(app)
            self.assertNotIn((20, 10), conv._conversations)

            await app.process_update(self.callback_update(app.bot, "mode:ask:0"))

        self.assertEqual(conv._conversations.get((20, 10)), GPT)

    async def test_nav_back_from_gpt_returns_to_main_menu_state(self):
        with (
            patch.object(main_tg, "ask_gpt", AsyncMock(return_value=GPT)),
            patch.object(main_tg, "fallback_menu", AsyncMock(return_value=MAIN_MENU)),
        ):
            app = self.build_app()
            conv = main_tg.register_handlers(app)
            self.prepare_topic(app)
            app._user_data[10]["nav_stack"] = [
                {"screen": "menu"},
                {"screen": "subjects"},
                {"screen": "topics", "textbook_id": 1},
                {"screen": "topic", "topic_index": 0, "topic_id": 1},
            ]
            await app.process_update(self.callback_update(app.bot, "mode:ask:0"))
            self.assertEqual(conv._conversations.get((20, 10)), GPT)

            await app.process_update(self.callback_update(app.bot, "nav_back"))

        self.assertEqual(conv._conversations.get((20, 10)), MAIN_MENU)
        self.assertEqual(app._user_data[10]["nav_stack"][-1]["screen"], "topic")

    async def test_quiz_and_kontrol_modes_route_to_their_handlers(self):
        quiz = AsyncMock(return_value=GET_VICTOR_ANSWER)
        kontrol = AsyncMock(return_value=GET_KONTROL_ANSWER)
        with (
            # run_mode вызывает эти функции из своего модуля topic_menu.
            patch.object(topic_menu, "victor_asver", quiz),
            patch.object(topic_menu, "hp_kontrol", kontrol),
            patch.object(main_tg, "fallback_menu", AsyncMock(return_value=MAIN_MENU)),
        ):
            app = self.build_app()
            conv = main_tg.register_handlers(app)
            self.prepare_topic(app)

            await app.process_update(self.callback_update(app.bot, "mode:quiz:0"))
            self.assertEqual(conv._conversations.get((20, 10)), GET_VICTOR_ANSWER)

            # Другие кнопки по теме доступны и во время викторины.
            await app.process_update(self.callback_update(app.bot, "mode:ktrl:0"))
            self.assertEqual(conv._conversations.get((20, 10)), GET_KONTROL_ANSWER)

        quiz.assert_awaited_once()
        kontrol.assert_awaited_once()

    async def test_assistant_short_requests_are_not_swallowed_by_ask_gpt(self):
        ask_gpt = AsyncMock(return_value=GPT)
        summary_answer = "1. Молекулы движутся.\n2. Между ними есть силы."
        with (
            patch.object(main_tg, "ask_gpt", ask_gpt),
            patch.object(main_tg, "fallback_menu", AsyncMock(return_value=MAIN_MENU)),
            patch.object(
                topic_menu,
                "get_topic_context",
                new=AsyncMock(return_value="Текст главы про молекулы."),
            ) as get_context,
            patch.object(
                topic_menu.llm, "ask", new=AsyncMock(return_value=summary_answer)
            ) as summary_llm,
            patch.object(
                gpt_handlers, "ask_gpt", new=AsyncMock(return_value=GPT)
            ) as topic_ask,
        ):
            app = self.build_app()
            conv = main_tg.register_handlers(app)
            self.prepare_topic(app)
            conv._conversations[(20, 10)] = GPT

            await app.process_update(self.message_update(app.bot, "перескажи кратко"))
            self.assertEqual(conv._conversations.get((20, 10)), MAIN_MENU)
            get_context.assert_awaited_once_with(10, "Тема 1")
            summary_llm.assert_awaited_once()
            ask_gpt.assert_not_awaited()

            conv._conversations[(20, 10)] = GPT
            await app.process_update(
                self.message_update(app.bot, "дай решение первой задачи")
            )

        topic_ask.assert_awaited_once()
        ask_gpt.assert_not_awaited()

    async def test_topic_entry_points_start_dialog_in_main_menu(self):
        open_topics = AsyncMock(return_value=MAIN_MENU)
        select_day = AsyncMock(return_value=MAIN_MENU)
        select_subject = AsyncMock(return_value=MAIN_MENU)
        pick_topic = AsyncMock(return_value=MAIN_MENU)
        with (
            patch.object(main_tg, "open_topics", open_topics),
            patch.object(main_tg, "select_day", select_day),
            patch.object(main_tg, "select_subject", select_subject),
            patch.object(main_tg, "pick_topic", pick_topic),
        ):
            app = self.build_app()
            conv = main_tg.register_handlers(app)
            for data, handler in (
                ("topic_start", open_topics),
                ("tday:1", select_day),
                ("tday:2", select_day),
                ("tday:all", select_day),
                ("tsubj:1", select_subject),
                ("t:0", pick_topic),
            ):
                with self.subTest(callback=data):
                    conv._conversations.clear()
                    await app.process_update(self.callback_update(app.bot, data))
                    self.assertEqual(conv._conversations.get((20, 10)), MAIN_MENU)
                    self.assertEqual(handler.await_count, 1)
                    handler.reset_mock()

    async def test_settings_submenus_and_book_list_are_reachable(self):
        settings = AsyncMock(return_value=SETTINGS)
        subjects = AsyncMock(return_value=SUBJECTS_SETUP)
        change_class = AsyncMock(return_value=GET_CLASS)
        books = AsyncMock(return_value=BOOK_PDF)
        book_start = AsyncMock(return_value=BOOK_PDF)
        with (
            patch.object(main_tg, "settings", settings),
            patch.object(main_tg, "open_subjects", subjects),
            patch.object(main_tg, "change_class", change_class),
            patch.object(main_tg, "show_my_books", books),
            patch.object(main_tg, "start_book_upload", book_start),
            patch.object(main_tg, "fallback_menu", AsyncMock(return_value=MAIN_MENU)),
        ):
            app = self.build_app()
            conv = main_tg.register_handlers(app)

            await app.process_update(self.callback_update(app.bot, "settings_menu"))
            self.assertEqual(conv._conversations.get((20, 10)), SETTINGS)

            await app.process_update(self.callback_update(app.bot, "subj_open"))
            self.assertEqual(conv._conversations.get((20, 10)), SUBJECTS_SETUP)

            # Возвращаемся в «Настройки» (в экране предметов такой кнопки нет).
            conv._conversations[(20, 10)] = SETTINGS
            await app.process_update(self.callback_update(app.bot, "change_class"))
            self.assertEqual(conv._conversations.get((20, 10)), GET_CLASS)

            # «Мои учебники» переводят активный диалог в загрузку PDF.
            await app.process_update(self.callback_update(app.bot, "book_list"))
            self.assertEqual(books.await_count, 1)
            self.assertEqual(conv._conversations.get((20, 10)), BOOK_PDF)

            conv._conversations.clear()
            await app.process_update(self.callback_update(app.bot, "book_start"))
            self.assertEqual(conv._conversations.get((20, 10)), BOOK_PDF)

        self.assertEqual(settings.await_count, 1)
        subjects.assert_awaited_once()
        change_class.assert_awaited_once()
        book_start.assert_awaited_once()

    async def test_book_toc_callback_enters_photo_upload_after_restart(self):
        upload_toc = AsyncMock(return_value=BOOK_TOC)
        with patch.object(main_tg, "upload_toc_prompt", upload_toc):
            app = self.build_app()
            conv = main_tg.register_handlers(app)

            await app.process_update(self.callback_update(app.bot, "book_toc:12"))

        upload_toc.assert_awaited_once()
        self.assertEqual(conv._conversations.get((20, 10)), BOOK_TOC)

    async def test_return_to_schedule_leaves_description_editing(self):
        schedule = AsyncMock(return_value=TEMPLES)
        save_description = AsyncMock(return_value=MAIN_MENU)
        with (
            patch.object(main_tg, "open_schedule", schedule),
            patch.object(main_tg, "save_schedule_edit", save_description),
        ):
            app = self.build_app()
            conv = main_tg.register_handlers(app)
            conv._conversations[(20, 10)] = EDITING_DESC

            await app.process_update(self.callback_update(app.bot, "open_schedule"))

        schedule.assert_awaited_once()
        save_description.assert_not_awaited()
        self.assertEqual(conv._conversations.get((20, 10)), TEMPLES)


if __name__ == "__main__":
    unittest.main()
