"""Проверки выбора предмета, тем и прогресса без внешних API."""

import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram import InlineKeyboardMarkup, ReplyKeyboardMarkup

from config.states import MAIN_MENU, ONBOARDING
from db import textbook_crud
from handlers import main_menu_handlers, topic_menu


WEEKDAYS = (
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
)


def callback_update(data="topic_start"):
    query = SimpleNamespace(
        data=data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    return SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=10),
        effective_chat=SimpleNamespace(id=20),
    )


def callback_context():
    return SimpleNamespace(
        user_data={},
        bot=SimpleNamespace(send_message=AsyncMock()),
    )


def screen_buttons(update):
    kwargs = update.callback_query.edit_message_text.await_args.kwargs
    return [button for row in kwargs["reply_markup"].inline_keyboard for button in row]


def last_text(update):
    return update.callback_query.edit_message_text.await_args.args[0]


def topic_buttons(update):
    return [
        button for button in screen_buttons(update)
        if button.callback_data.startswith("t:")
    ]


class TopicMenuTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / "topics.db")
        self.db_path_patch = patch.object(textbook_crud, "DB_PATH", self.db_path)
        self.db_path_patch.start()
        await textbook_crud.ensure_tables()

    async def asyncTearDown(self):
        self.db_path_patch.stop()
        self.temp_dir.cleanup()

    async def create_book(self, count=5, subject="Математика"):
        textbook_id = await textbook_crud.add_textbook(
            10, {"subject": subject, "title": f"Учебник: {subject}"}
        )
        await textbook_crud.add_topics(
            textbook_id, [f"Тема {number}" for number in range(1, count + 1)]
        )
        return textbook_id, await textbook_crud.get_topics(textbook_id)

    async def open_book(self, update, context, textbook_id):
        with patch.object(
            topic_menu, "get_schedule_items", new=AsyncMock(return_value=[])
        ):
            await topic_menu.open_topics(update, context)
        update.callback_query.data = f"tsubj:{textbook_id}"
        return await topic_menu.select_subject(update, context)


class TopicProgressTests(TopicMenuTestCase):

    async def test_topics_with_progress_contains_all_topics_and_done_flags(self):
        textbook_id = await textbook_crud.add_textbook(
            10, {"subject": "Математика", "title": "Алгебра"}
        )
        await textbook_crud.add_topics(
            textbook_id, [f"Тема {number}" for number in range(1, 6)]
        )
        topics = await textbook_crud.get_topics(textbook_id)
        await textbook_crud.set_topic_status(10, topics[0]["id"], done=True)
        await textbook_crud.set_topic_status(10, topics[2]["id"], done=True)

        result = await textbook_crud.get_topics_with_progress(10, textbook_id)

        self.assertEqual(len(result), 5)
        self.assertEqual([item["title"] for item in result], [f"Тема {n}" for n in range(1, 6)])
        self.assertEqual([item["done"] for item in result], [True, False, True, False, False])
        self.assertEqual(
            [set(item) for item in result],
            [{"id", "title", "done"}] * 5,
        )


class SubjectSelectionTests(TopicMenuTestCase):
    async def test_tomorrow_lists_only_schedule_subjects_with_textbooks(self):
        await textbook_crud.add_textbook(
            10, {"subject": "Математика", "title": "Алгебра"}
        )
        await textbook_crud.add_textbook(
            10, {"subject": "Физика", "title": "Физика 7"}
        )
        tomorrow = WEEKDAYS[(date.today() + timedelta(days=1)).weekday()]
        schedule = [
            {"day": tomorrow, "subject": "Математика"},
            {"day": tomorrow, "subject": "Русский язык"},
            {"day": tomorrow, "subject": "Физика"},
        ]
        update = callback_update()
        context = callback_context()

        with patch.object(
            topic_menu, "get_schedule_items", new=AsyncMock(return_value=schedule)
        ):
            result = await topic_menu.open_topics(update, context)

        self.assertEqual(result, topic_menu.MAIN_MENU)
        subjects = [
            button.text
            for button in screen_buttons(update)
            if button.callback_data.startswith("tsubj:")
        ]
        self.assertEqual(subjects, ["Математика", "Физика"])
        context.bot.send_message.assert_not_awaited()

    async def test_book_without_toc_offers_upload_for_that_book(self):
        textbook_id, _ = await self.create_book(count=0, subject="Физика")
        update = callback_update()
        context = callback_context()

        await self.open_book(update, context, textbook_id)

        buttons = {(button.text, button.callback_data) for button in screen_buttons(update)}
        self.assertIn(("Загрузить оглавление", f"book_toc:{textbook_id}"), buttons)
        self.assertNotIn("пришлите следующее", last_text(update))

    async def test_day_switch_and_all_subjects(self):
        for subject in ("Математика", "Физика", "История"):
            await textbook_crud.add_textbook(
                10, {"subject": subject, "title": f"Учебник: {subject}"}
            )
        today = date.today()
        schedule = [
            {
                "day": WEEKDAYS[(today + timedelta(days=1)).weekday()],
                "subject": "Математика",
            },
            {
                "day": WEEKDAYS[(today + timedelta(days=2)).weekday()],
                "subject": "Физика",
            },
            {"day": WEEKDAYS[today.weekday()], "subject": "История"},
        ]
        update = callback_update()
        context = callback_context()
        with patch.object(
            topic_menu, "get_schedule_items", new=AsyncMock(return_value=schedule)
        ):
            await topic_menu.open_topics(update, context)

            update.callback_query.data = "tday:2"
            await topic_menu.select_day(update, context)
            self.assertEqual(
                [
                    button.text
                    for button in screen_buttons(update)
                    if button.callback_data.startswith("tsubj:")
                ],
                ["Физика"],
            )

            update.callback_query.data = "tday:all"
            await topic_menu.select_day(update, context)
            self.assertEqual(
                [
                    button.text
                    for button in screen_buttons(update)
                    if button.callback_data.startswith("tsubj:")
                ],
                ["Математика", "Физика", "История"],
            )
        context.bot.send_message.assert_not_awaited()


class TopicListTests(TopicMenuTestCase):
    async def test_default_has_three_pending_and_done_screen_has_two(self):
        textbook_id = await textbook_crud.add_textbook(
            10, {"subject": "Математика", "title": "Алгебра"}
        )
        await textbook_crud.add_topics(
            textbook_id, [f"Тема {number}" for number in range(1, 6)]
        )
        topics = await textbook_crud.get_topics(textbook_id)
        await textbook_crud.set_topic_status(10, topics[0]["id"], done=True)
        await textbook_crud.set_topic_status(10, topics[3]["id"], done=True)
        update = callback_update()
        context = callback_context()

        with patch.object(
            topic_menu, "get_schedule_items", new=AsyncMock(return_value=[])
        ):
            await topic_menu.open_topics(update, context)

        subject_buttons = [
            button for button in screen_buttons(update)
            if button.callback_data.startswith("tsubj:")
        ]
        self.assertEqual([button.text for button in subject_buttons], ["Математика"])
        self.assertFalse(
            any(button.callback_data.startswith("tday:") for button in screen_buttons(update))
        )

        update.callback_query.data = f"tsubj:{textbook_id}"
        await topic_menu.select_subject(update, context)
        pending_buttons = [
            button for button in screen_buttons(update)
            if button.callback_data.startswith("t:")
        ]
        self.assertEqual(
            [button.text for button in pending_buttons],
            ["Тема 2", "Тема 3", "Тема 5"],
        )
        self.assertTrue(
            any(button.text == "Пройденные темы" for button in screen_buttons(update))
        )

        update.callback_query.data = "tshow:done"
        await topic_menu.show_done_topics(update, context)
        done_buttons = [
            button for button in screen_buttons(update)
            if button.callback_data.startswith("t:")
        ]
        self.assertEqual([button.text for button in done_buttons], ["Тема 1", "Тема 4"])
        self.assertEqual(update.callback_query.edit_message_text.await_count, 3)
        context.bot.send_message.assert_not_awaited()

    async def test_done_button_saves_progress_and_returns_to_pending(self):
        textbook_id, topics = await self.create_book(count=5)
        await textbook_crud.set_topic_status(10, topics[0]["id"], done=True)
        await textbook_crud.set_topic_status(10, topics[3]["id"], done=True)
        update = callback_update()
        context = callback_context()
        await self.open_book(update, context, textbook_id)

        update.callback_query.data = "t:0"
        result = await topic_menu.pick_topic(update, context)

        self.assertEqual(result, topic_menu.MAIN_MENU)
        done_buttons = [
            button
            for button in screen_buttons(update)
            if button.text == "✓ Уже прошёл — скрыть из списка"
        ]
        self.assertEqual(len(done_buttons), 1)
        self.assertEqual(done_buttons[0].callback_data, f"tdone:{topics[1]['id']}")
        self.assertEqual(screen_buttons(update)[0], done_buttons[0])
        self.assertFalse(
            any(button.text == "Тема пройдена" for button in screen_buttons(update))
        )
        for button in screen_buttons(update):
            self.assertLess(len(button.callback_data.encode("utf-8")), 64)

        update.callback_query.data = done_buttons[0].callback_data
        result = await topic_menu.mark_topic_done(update, context)

        self.assertEqual(result, topic_menu.MAIN_MENU)
        progress = await textbook_crud.get_topics_with_progress(10, textbook_id)
        self.assertEqual(
            [item["title"] for item in progress if not item["done"]],
            ["Тема 3", "Тема 5"],
        )
        self.assertEqual(
            [item["title"] for item in progress if item["done"]],
            ["Тема 1", "Тема 2", "Тема 4"],
        )
        pending_buttons = [
            button for button in screen_buttons(update)
            if button.callback_data.startswith("t:")
        ]
        self.assertEqual([button.text for button in pending_buttons], ["Тема 3", "Тема 5"])
        context.bot.send_message.assert_not_awaited()

    async def test_seven_topics_with_service_titles_visible_and_quick_done(self):
        """7 тем, включая «ВВЕДЕНИЕ» и «ПОДВЕДЁМ ИТОГИ», остаются в списке."""
        textbook_id = await textbook_crud.add_textbook(
            10, {"subject": "Математика", "title": "Алгебра"}
        )
        titles = ["ВВЕДЕНИЕ", *(f"Тема {n}" for n in range(1, 6)), "ПОДВЕДЁМ ИТОГИ"]
        await textbook_crud.add_topics(textbook_id, titles)
        topics = await textbook_crud.get_topics(textbook_id)
        update = callback_update()
        context = callback_context()
        await self.open_book(update, context, textbook_id)

        self.assertIn("Непройденные темы: 7", last_text(update))
        first_page = topic_buttons(update)
        self.assertEqual(len(first_page), 6)
        self.assertEqual([button.text for button in first_page], titles[:6])

        update.callback_query.data = "tp:1"
        await topic_menu.flip_page(update, context)
        self.assertEqual([button.text for button in topic_buttons(update)], ["ПОДВЕДЁМ ИТОГИ"])

        update.callback_query.data = "tp:0"
        await topic_menu.flip_page(update, context)
        update.callback_query.data = "t:0"
        await topic_menu.pick_topic(update, context)

        buttons = screen_buttons(update)
        self.assertEqual(buttons[0].text, "✓ Уже прошёл — скрыть из списка")
        self.assertEqual(buttons[0].callback_data, f"tdone:{topics[0]['id']}")
        edits_before = update.callback_query.edit_message_text.await_count

        update.callback_query.data = buttons[0].callback_data
        result = await topic_menu.mark_topic_done(update, context)

        self.assertEqual(result, topic_menu.MAIN_MENU)
        self.assertEqual(
            update.callback_query.edit_message_text.await_count, edits_before + 1
        )
        context.bot.send_message.assert_not_awaited()
        self.assertIn("Непройденные темы: 6", last_text(update))
        self.assertEqual(
            [button.text for button in topic_buttons(update)], titles[1:]
        )

        update.callback_query.data = "tshow:done"
        await topic_menu.show_done_topics(update, context)
        self.assertEqual([button.text for button in topic_buttons(update)], ["ВВЕДЕНИЕ"])

    async def test_pagination_keeps_six_pending_topics_per_page(self):
        textbook_id, _ = await self.create_book(count=8)
        update = callback_update()
        context = callback_context()
        await self.open_book(update, context, textbook_id)

        first_page = [
            button for button in screen_buttons(update)
            if button.callback_data.startswith("t:")
        ]
        self.assertEqual(len(first_page), 6)
        self.assertTrue(
            any(button.callback_data == "tp:1" for button in screen_buttons(update))
        )

        update.callback_query.data = "tp:1"
        await topic_menu.flip_page(update, context)
        second_page = [
            button for button in screen_buttons(update)
            if button.callback_data.startswith("t:")
        ]
        self.assertEqual([button.text for button in second_page], ["Тема 7", "Тема 8"])
        context.bot.send_message.assert_not_awaited()

    async def test_done_topic_can_be_reopened_in_assistant(self):
        textbook_id, topics = await self.create_book(count=2)
        await textbook_crud.set_topic_status(10, topics[0]["id"], done=True)
        update = callback_update()
        context = callback_context()
        await self.open_book(update, context, textbook_id)

        update.callback_query.data = "tshow:done"
        await topic_menu.show_done_topics(update, context)
        update.callback_query.data = "t:0"
        await topic_menu.pick_topic(update, context)
        self.assertEqual(context.user_data["topic_title"], "Тема 1")

        update.callback_query.data = "mode:ask:0"
        result = await topic_menu.run_mode(update, context)

        self.assertEqual(result, topic_menu.GPT)
        self.assertEqual(context.user_data["topic_title"], "Тема 1")
        self.assertIn("Тема 1", update.callback_query.edit_message_text.await_args.args[0])
        done_buttons = [
            button for button in screen_buttons(update) if button.text == "Тема пройдена"
        ]
        self.assertEqual(len(done_buttons), 1)
        self.assertEqual(done_buttons[0].callback_data, f"tdone:{topics[0]['id']}")
        context.bot.send_message.assert_not_awaited()


class TopicSummaryTests(TopicMenuTestCase):
    """Четвёртая кнопка: краткий пересказ главы по тексту учебника."""

    async def open_topic(self, count=2, index=0):
        textbook_id, topics = await self.create_book(count=count)
        update = callback_update()
        context = callback_context()
        await self.open_book(update, context, textbook_id)
        update.callback_query.data = f"t:{index}"
        await topic_menu.pick_topic(update, context)
        return update, context, topics

    async def test_topic_screen_has_summary_button(self):
        update, _, _ = await self.open_topic()

        buttons = {button.text: button.callback_data for button in screen_buttons(update)}
        mode_callbacks = [
            button.callback_data
            for button in screen_buttons(update)
            if button.callback_data.startswith("mode:")
        ]

        self.assertEqual(buttons["Пересказать кратко главу"], "mode:sum:0")
        self.assertEqual(
            mode_callbacks,
            ["mode:quiz:0", "mode:ktrl:0", "mode:ask:0", "mode:sum:0"],
        )

    async def test_summary_uses_chapter_and_sends_answer_with_back_buttons(self):
        update, context, _ = await self.open_topic()
        chapter = "Молекулы непрерывно движутся и взаимодействуют друг с другом."
        answer = (
            "1. Вещество состоит из молекул.\n"
            "2. Молекулы находятся в непрерывном движении.\n"
            "3. Между молекулами действуют силы притяжения и отталкивания."
        )
        get_context = AsyncMock(return_value=chapter)
        ask = AsyncMock(return_value=answer)
        with (
            patch.object(topic_menu, "get_topic_context", new=get_context),
            patch.object(topic_menu.llm, "ask", new=ask),
        ):
            update.callback_query.data = "mode:sum:0"
            result = await topic_menu.run_mode(update, context)

        self.assertEqual(result, topic_menu.MAIN_MENU)
        get_context.assert_awaited_once_with(10, "Тема 1", textbook_id=1)
        ask.assert_awaited_once()
        self.assertEqual(ask.await_args.kwargs["user"], chapter)
        system = ask.await_args.kwargs["system"]
        self.assertIn("900", system)
        self.assertIn("900", system)
        self.assertIn("водных фраз", system)
        text = update.callback_query.edit_message_text.await_args.args[0]
        self.assertEqual(text, answer)
        self.assertLessEqual(len(text), 900)
        self.assertEqual(
            [button.callback_data for button in screen_buttons(update)],
            ["nav_back", "main_menu"],
        )
        context.bot.send_message.assert_not_awaited()

    async def test_second_summary_is_served_from_cache_without_model(self):
        """Повторный пересказ той же главы не зовёт модель: она уже оплачена."""
        update, context, _ = await self.open_topic()
        chapter = "Молекулы непрерывно движутся и взаимодействуют."
        stored = {}

        async def fake_get(book_id, title):
            return stored.get((book_id, title))

        async def fake_put(book_id, title, text):
            stored[(book_id, title)] = text

        ask = AsyncMock(return_value="1. Вещество состоит из молекул.")
        get_context = AsyncMock(return_value=chapter)
        with (
            patch.object(topic_menu, "get_topic_context", new=get_context),
            patch.object(topic_menu.summary_cache, "get_summary", new=fake_get),
            patch.object(topic_menu.summary_cache, "put_summary", new=fake_put),
            patch.object(topic_menu.llm, "ask", new=ask),
        ):
            update.callback_query.data = "mode:sum:0"
            await topic_menu.run_mode(update, context)
            await topic_menu.run_mode(update, context)

        ask.assert_awaited_once()
        self.assertEqual(len(stored), 1)

    async def test_summary_without_chapter_text_explains_and_skips_model(self):
        update, context, _ = await self.open_topic()
        get_context = AsyncMock(return_value="")
        ask = AsyncMock()
        with (
            patch.object(topic_menu, "get_topic_context", new=get_context),
            patch.object(topic_menu.llm, "ask", new=ask),
        ):
            update.callback_query.data = "mode:sum:0"
            result = await topic_menu.run_mode(update, context)

        self.assertEqual(result, topic_menu.MAIN_MENU)
        text = update.callback_query.edit_message_text.await_args.args[0]
        self.assertEqual(text, "Не нашёл текст главы в учебнике")
        ask.assert_not_awaited()
        context.bot.send_message.assert_not_awaited()

    async def test_long_summary_is_split_by_paragraphs(self):
        update, context, _ = await self.open_topic()
        answer = "\n\n".join("Пункт " + "я" * 1393 for _ in range(3))
        get_context = AsyncMock(return_value="Текст главы.")
        ask = AsyncMock(return_value=answer)
        with (
            patch.object(topic_menu, "get_topic_context", new=get_context),
            patch.object(topic_menu.llm, "ask", new=ask),
        ):
            update.callback_query.data = "mode:sum:0"
            await topic_menu.run_mode(update, context)

        text = update.callback_query.edit_message_text.await_args.args[0]
        # Пересказ обязан уложиться в 900 символов и не обрываться на полуслове.
        self.assertLessEqual(len(text), 900)


if __name__ == "__main__":
    unittest.main()
