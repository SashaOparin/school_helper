"""Кнопка «Показать главу полностью»: текст учебника частями, без модели.

Кнопка обязана отдавать главу как в учебнике: ни пересказа, ни обращения к
модели. Длинная глава режется на части не больше 3800 символов по границам
абзацев и предложений, склейка частей равна исходному тексту.
"""

import asyncio
from contextlib import closing
import re
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image
from db import textbook_crud
from telegram.error import BadRequest

from config.states import MAIN_MENU
from handlers import nav, topic_menu
from services import topic_context


TOPICS = [
    {"id": 11, "title": "§ 1. Что изучает физика", "done": False},
    {"id": 12, "title": "§ 2. Молекулы", "done": False},
]
SENTENCE = "Молекулы непрерывно движутся и взаимодействуют друг с другом. "


def make_chapter(length: int = 9000) -> str:
    """Глава ровно length символов: три абзаца из целых предложений."""
    paragraphs = []
    left = length - 4  # два разделителя «\n\n»
    while left > 0:
        size = min(left, 2999)
        block = (SENTENCE * (size // len(SENTENCE) + 1))[:size]
        paragraphs.append(block)
        left -= size
    text = "\n\n".join(paragraphs)
    assert len(text) == length, len(text)
    return text


def callback_update(data: str = "full_chapter:1"):
    query = SimpleNamespace(
        data=data,
        message=SimpleNamespace(id=5, message_id=5, reply_text=AsyncMock()),
        from_user=SimpleNamespace(id=10),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    return SimpleNamespace(
        callback_query=query,
        effective_user=SimpleNamespace(id=10),
        effective_chat=SimpleNamespace(id=20),
        effective_message=SimpleNamespace(text=""),
    )


def callback_context(user_data=None):
    return SimpleNamespace(
        user_data=dict(user_data or {}),
        job_queue=None,
        bot=SimpleNamespace(
            send_message=AsyncMock(),
            send_photo=AsyncMock(),
        ),
    )


def screen_buttons(update):
    markup = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    return [button for row in markup.inline_keyboard for button in row]


def sent_texts(context):
    texts = []
    for call in context.bot.send_message.await_args_list:
        if call.kwargs.get("text") is not None:
            texts.append(call.kwargs["text"])
        elif len(call.args) > 1:
            texts.append(call.args[1])
    return texts


def sent_markups(context):
    return [call.kwargs.get("reply_markup") for call in context.bot.send_message.await_args_list]


def llm_counter():
    """Мок модели со счётчиком: кнопка не должна его сдвинуть ни на 1."""
    calls = {"count": 0}

    async def ask(*args, **kwargs):
        calls["count"] += 1
        return "ответ модели"

    return calls, AsyncMock(side_effect=ask)


def chapter_body(message_text: str) -> str:
    """Кусок главы без подписи части и без маркера конца главы."""
    body = message_text.split("\n\n", 1)[1]
    return body.removesuffix("\n\n— Конец главы —")


def photo_calls(context):
    return context.bot.send_photo.await_args_list


class FullChapterImageTests(unittest.IsolatedAsyncioTestCase):
    async def test_markdown_image_links_are_cut_and_photos_sent(self):
        """Ссылки на картинки вырезаны, сами картинки ушли фотографиями."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            image_dir = root / "img"
            image_dir.mkdir()
            first = image_dir / "page_1_1.jpeg"
            second = image_dir / "page_1_2.jpeg"
            first.write_bytes(b"one")
            second.write_bytes(b"two")
            chapter = (
                "Вещество состоит из молекул.\n\n"
                "![рис. 1.1](img/page_1_1.jpeg)\n\n"
                "Молекулы непрерывно движутся.\n\n"
                "![рис. 1.2](img/page_1_2.jpeg)\n"
            )
            update = callback_update("full_chapter:1")
            context = callback_context(
                {"topic_list": [dict(topic) for topic in TOPICS]}
            )
            with (
                patch.object(
                    topic_menu, "get_topic_context", new=AsyncMock(return_value=chapter)
                ),
                patch.object(
                    topic_menu, "_book_md_dir", new=AsyncMock(return_value=root)
                ),
            ):
                result = await topic_menu.show_full_chapter(update, context)

            self.assertEqual(result, MAIN_MENU)
            sent = update.callback_query.edit_message_text.await_args.args[0]
            self.assertNotIn("![", sent)
            self.assertNotIn("page_1_1.jpeg", sent)
            self.assertIn("Вещество состоит из молекул.", sent)
            self.assertEqual(
                update.callback_query.edit_message_text.await_args.kwargs["parse_mode"],
                "HTML",
            )

            calls = photo_calls(context)
            self.assertEqual(len(calls), 2)
            self.assertEqual(
                [Path(call.kwargs["photo"]) for call in calls], [first, second]
            )
            self.assertEqual(
                [call.kwargs["caption"] for call in calls],
                ["Рис. 1.1", "Рис. 1.2"],
            )
            for call in calls:
                self.assertNotIn("reply_markup", call.kwargs)

    async def test_more_than_ten_images_sends_exactly_ten(self):
        """Не больше MAX_IMAGES=10 фотографий за вызов."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "img").mkdir()
            links = []
            for number in range(1, 13):
                name = f"page_1_{number}.jpeg"
                (root / "img" / name).write_bytes(b"x")
                links.append(f"![рис. 1.{number}](img/{name})")
            chapter = "Текст главы.\n\n" + "\n\n".join(links)
            update = callback_update("full_chapter:1")
            context = callback_context(
                {"topic_list": [dict(topic) for topic in TOPICS]}
            )
            with (
                patch.object(
                    topic_menu, "get_topic_context", new=AsyncMock(return_value=chapter)
                ),
                patch.object(
                    topic_menu, "_book_md_dir", new=AsyncMock(return_value=root)
                ),
            ):
                await topic_menu.show_full_chapter(update, context)

            self.assertEqual(topic_menu.MAX_IMAGES, 10)
            self.assertEqual(len(photo_calls(context)), 10)

    async def test_broken_image_path_does_not_stop_others(self):
        """Битой картинки нет на диске — остальные всё равно отправлены."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "img").mkdir()
            (root / "img" / "ok1.jpeg").write_bytes(b"1")
            (root / "img" / "ok2.jpeg").write_bytes(b"2")
            chapter = (
                "Текст главы.\n\n"
                "![рис. 1.1](img/ok1.jpeg)\n\n"
                "![рис. 1.2](img/missing.jpeg)\n\n"
                "![рис. 1.3](img/ok2.jpeg)\n"
            )
            update = callback_update("full_chapter:1")
            context = callback_context(
                {"topic_list": [dict(topic) for topic in TOPICS]}
            )
            with (
                patch.object(
                    topic_menu, "get_topic_context", new=AsyncMock(return_value=chapter)
                ),
                patch.object(
                    topic_menu, "_book_md_dir", new=AsyncMock(return_value=root)
                ),
            ):
                await topic_menu.show_full_chapter(update, context)

            calls = photo_calls(context)
            self.assertEqual(len(calls), 2)
            self.assertEqual(
                [Path(call.kwargs["photo"]).name for call in calls],
                ["ok1.jpeg", "ok2.jpeg"],
            )
            self.assertEqual(
                [call.kwargs["caption"] for call in calls],
                ["Рис. 1.1", "Рис. 1.3"],
            )

    async def test_send_photo_failure_keeps_sending_others(self):
        """Ошибка отправки одной картинки не обрывает остальные."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "img").mkdir()
            for name in ("a.jpeg", "b.jpeg", "c.jpeg"):
                (root / "img" / name).write_bytes(b"x")
            chapter = (
                "Текст главы.\n\n"
                "![рис. 1.1](img/a.jpeg)\n\n"
                "![рис. 1.2](img/b.jpeg)\n\n"
                "![рис. 1.3](img/c.jpeg)\n"
            )
            update = callback_update("full_chapter:1")
            context = callback_context(
                {"topic_list": [dict(topic) for topic in TOPICS]}
            )
            context.bot.send_photo = AsyncMock(
                side_effect=[None, BadRequest("wrong file"), None]
            )
            with (
                patch.object(
                    topic_menu, "get_topic_context", new=AsyncMock(return_value=chapter)
                ),
                patch.object(
                    topic_menu, "_book_md_dir", new=AsyncMock(return_value=root)
                ),
            ):
                await topic_menu.show_full_chapter(update, context)

            self.assertEqual(context.bot.send_photo.await_count, 3)

    async def test_oversized_image_is_skipped(self):
        """Картинка больше 5 МБ не отправляется, остальные уходят."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "img").mkdir()
            (root / "img" / "small.jpeg").write_bytes(b"x")
            big = root / "img" / "big.jpeg"
            with big.open("wb") as handle:
                handle.truncate(topic_menu.MAX_IMAGE_BYTES + 1)
            chapter = (
                "Текст главы.\n\n"
                "![рис. 1.1](img/small.jpeg)\n\n"
                "![рис. 1.2](img/big.jpeg)\n"
            )
            update = callback_update("full_chapter:1")
            context = callback_context(
                {"topic_list": [dict(topic) for topic in TOPICS]}
            )
            with (
                patch.object(
                    topic_menu, "get_topic_context", new=AsyncMock(return_value=chapter)
                ),
                patch.object(
                    topic_menu, "_book_md_dir", new=AsyncMock(return_value=root)
                ),
            ):
                await topic_menu.show_full_chapter(update, context)

            calls = photo_calls(context)
            self.assertEqual(len(calls), 1)
            self.assertEqual(Path(calls[0].kwargs["photo"]).name, "small.jpeg")

    async def test_tiny_letter_fragment_is_not_sent_as_photo(self):
        """Обрывок буквы из PDF (8×8) пропускается, настоящий рисунок уходит."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "img").mkdir()
            Image.new("RGB", (8, 8)).save(root / "img" / "fragment.png")
            figure = root / "img" / "figure.jpeg"
            Image.new("RGB", (120, 90)).save(figure)
            chapter = (
                "Текст главы.\n\n"
                "![рис. 1.1](img/fragment.png)\n\n"
                "![рис. 1.2](img/figure.jpeg)\n"
            )
            update = callback_update("full_chapter:1")
            context = callback_context(
                {"topic_list": [dict(topic) for topic in TOPICS]}
            )
            with (
                patch.object(
                    topic_menu, "get_topic_context", new=AsyncMock(return_value=chapter)
                ),
                patch.object(
                    topic_menu, "_book_md_dir", new=AsyncMock(return_value=root)
                ),
            ):
                await topic_menu.show_full_chapter(update, context)

            calls = photo_calls(context)
            self.assertEqual(len(calls), 1)
            self.assertEqual(Path(calls[0].kwargs["photo"]), figure)
            self.assertEqual(calls[0].kwargs["caption"], "Рис. 1.2")

    async def test_chapter_without_images_sends_no_photos(self):
        """Нет ссылок — нет ни фотографий, ни обращения к папке учебника."""
        update = callback_update("full_chapter:1")
        context = callback_context({"topic_list": [dict(topic) for topic in TOPICS]})
        lookup = AsyncMock(return_value=Path("."))
        with (
            patch.object(
                topic_menu,
                "get_topic_context",
                new=AsyncMock(return_value="Текст главы без картинок."),
            ),
            patch.object(topic_menu, "_book_md_dir", new=lookup),
        ):
            await topic_menu.show_full_chapter(update, context)

        lookup.assert_not_awaited()
        context.bot.send_photo.assert_not_awaited()


class MarkdownToHtmlTests(unittest.TestCase):
    def test_heading_becomes_bold_line(self):
        html = topic_menu._md_to_html("## § 3. Молекулы\n\nТекст главы.")
        self.assertIn("<b>§ 3. Молекулы</b>", html)
        self.assertNotIn("##", html)

    def test_table_becomes_pre_without_pipes(self):
        source = (
            "| Термин | Значение |\n"
            "|---|---|\n"
            "| Масса | кг |\n"
            "| Сила | Н |\n"
        )
        html = topic_menu._md_to_html(source)

        self.assertEqual(html.count("<pre>"), 1)
        self.assertEqual(html.count("</pre>"), 1)
        self.assertNotIn("---", html)
        outside = re.sub(r"<pre>.*?</pre>", "", html, flags=re.DOTALL)
        self.assertNotIn("|", outside)
        block = re.search(r"<pre>(.*?)</pre>", html, flags=re.DOTALL).group(1)
        lines = block.split("\n")
        self.assertEqual(len(lines), 3, "шапка + две строки, разделитель выброшен")
        self.assertTrue(lines[0].startswith("Термин"))
        self.assertTrue(lines[1].startswith("Масса"))
        # Колонки выровнены: значение начинается на одной позиции.
        self.assertEqual(lines[0].index("Значение"), lines[1].index("кг"))
        self.assertEqual(lines[1].index("кг"), lines[2].index("Н"))

    def test_source_html_is_escaped(self):
        html = topic_menu._md_to_html("Формула <b> и 5 & 7 > 3")
        self.assertIn("&lt;b&gt;", html)
        self.assertIn("5 &amp; 7 &gt; 3", html)
        self.assertNotIn("<b> и", html)

    def test_bold_italic_and_code(self):
        html = topic_menu._md_to_html("**жирный**, *курсив* и `код`")
        self.assertIn("<b>жирный</b>", html)
        self.assertIn("<i>курсив</i>", html)
        self.assertIn("<code>код</code>", html)
        self.assertNotIn("**", html)

    def test_dash_bullets_become_dots_and_numbering_stays(self):
        html = topic_menu._md_to_html("- Первый пункт\n• Второй пункт\n1. Третий")
        self.assertIn("• Первый пункт", html)
        self.assertIn("• Второй пункт", html)
        self.assertNotIn("- Первый", html)
        self.assertIn("1. Третий", html)

    def test_source_tags_inside_code_stay_escaped(self):
        html = topic_menu._md_to_html("Код `<b>` в тексте")
        self.assertIn("<code>&lt;b&gt;</code>", html)

    def test_paragraphs_are_separated_by_blank_line(self):
        html = topic_menu._md_to_html("Первый абзац.\n\nВторой абзац.")
        self.assertEqual(html, "Первый абзац.\n\nВторой абзац.")

    def test_hard_wrapped_lines_become_one_paragraph(self):
        html = topic_menu._md_to_html(
            "Вещество состоит из мельчайших\n"
            "частиц, между которыми есть\n"
            "промежутки."
        )
        self.assertEqual(
            html,
            "Вещество состоит из мельчайших частиц, между которыми есть промежутки.",
        )

    def test_line_break_hyphen_is_removed(self):
        html = topic_menu._md_to_html("Строение веще-\nства")
        self.assertIn("Строение вещества", html)
        self.assertNotIn("веще- ства", html)

    def test_heading_and_list_items_are_on_their_own_lines(self):
        html = topic_menu._md_to_html(
            "## § 11. Строение вещества\n"
            "- Первый пункт\n"
            "- Второй пункт\n"
            "1. Третий пункт"
        )
        self.assertEqual(
            html.split("\n"),
            [
                "<b>§ 11. Строение вещества</b>",
                "",
                "• Первый пункт",
                "• Второй пункт",
                "1. Третий пункт",
            ],
        )


class HtmlFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_bad_html_edit_is_retried_as_plain(self):
        """Telegram отклонил разметку — та же часть уходит без parse_mode."""
        chapter = "## Заголовок\n\nТекст главы."
        update = callback_update("full_chapter:1")
        context = callback_context({"topic_list": [dict(topic) for topic in TOPICS]})
        update.callback_query.edit_message_text = AsyncMock(
            side_effect=[BadRequest("Can't parse entities"), None]
        )
        with patch.object(
            topic_menu, "get_topic_context", new=AsyncMock(return_value=chapter)
        ):
            await topic_menu.show_full_chapter(update, context)

        calls = update.callback_query.edit_message_text.await_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].kwargs["parse_mode"], "HTML")
        self.assertNotIn("parse_mode", calls[1].kwargs)
        self.assertIn("## Заголовок", calls[1].args[0])
        self.assertNotIn("<b>", calls[1].args[0])

    async def test_bad_html_new_message_is_retried_as_plain(self):
        """Новое сообщение с HTML отклонено — повтор без разметки."""
        chapter = "## Заголовок\n\nТекст главы."
        update = callback_update("full_chapter:1")
        update.callback_query.message = None
        context = callback_context({"topic_list": [dict(topic) for topic in TOPICS]})
        context.bot.send_message = AsyncMock(
            side_effect=[BadRequest("Can't parse entities"), SimpleNamespace(message_id=7)]
        )
        with patch.object(
            topic_menu, "get_topic_context", new=AsyncMock(return_value=chapter)
        ):
            await topic_menu.show_full_chapter(update, context)

        calls = context.bot.send_message.await_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].kwargs["parse_mode"], "HTML")
        self.assertNotIn("parse_mode", calls[1].kwargs)
        self.assertIn("## Заголовок", calls[1].args[1])


class FullChapterButtonTests(unittest.IsolatedAsyncioTestCase):
    async def test_topic_card_has_full_chapter_button(self):
        """На карточке темы есть кнопка с callback full_chapter:<index>."""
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
        buttons = {button.text: button.callback_data for button in screen_buttons(update)}
        self.assertEqual(buttons["Показать главу полностью"], "full_chapter:1")
        # Кнопка стоит сразу после краткого пересказа и не ломает режимы.
        callbacks = [button.callback_data for button in screen_buttons(update)]
        self.assertEqual(
            callbacks[callbacks.index("mode:sum:1") + 1], "full_chapter:1"
        )
        self.assertIn("mode:quiz:1", callbacks)

    async def test_invalid_index_returns_to_topic_list(self):
        """Битый или устаревший index — список тем, без чтения учебника."""
        update = callback_update("full_chapter:99")
        context = callback_context({"topic_list": [dict(topic) for topic in TOPICS]})
        get_context = AsyncMock(return_value="Текст главы")
        with patch.object(topic_menu, "get_topic_context", new=get_context):
            result = await topic_menu.show_full_chapter(update, context)

        self.assertEqual(result, MAIN_MENU)
        get_context.assert_not_awaited()
        self.assertIn(
            "Над чем поработаем сегодня?",
            update.callback_query.edit_message_text.await_args.args[0],
        )


class FullChapterTextTests(unittest.IsolatedAsyncioTestCase):
    async def test_nine_thousand_chars_become_three_parts(self):
        """9000 символов → 3 части, каждая ≤ 3800, склейка равна исходнику."""
        chapter = make_chapter(9000)
        update = callback_update("full_chapter:1")
        context = callback_context(
            {"topic_list": [dict(topic) for topic in TOPICS]},
        )
        calls, ask = llm_counter()
        get_context = AsyncMock(return_value=chapter)
        with (
            patch.object(topic_menu, "get_topic_context", new=get_context),
            patch.object(topic_menu.llm, "ask", new=ask),
        ):
            result = await topic_menu.show_full_chapter(update, context)

        self.assertEqual(result, MAIN_MENU)
        get_context.assert_awaited_once()
        self.assertEqual(get_context.await_args.args[:2], (10, "§ 2. Молекулы"))
        self.assertGreaterEqual(get_context.await_args.kwargs["max_chars"], 60000)

        first = update.callback_query.edit_message_text.await_args.args[0]
        messages = [first, *sent_texts(context)]
        self.assertEqual(len(messages), 3)
        self.assertEqual(calls["count"], 0, "кнопка не должна звать модель")

        bodies = [chapter_body(message) for message in messages]
        for body in bodies:
            self.assertLessEqual(len(body), topic_menu.FULL_CHAPTER_PART_CHARS)
        # HTML переформатирует абзацы, но не теряет и не добавляет слов.
        plain = [re.sub(r"<[^>]+>", "", body) for body in bodies]
        self.assertEqual(
            " ".join(" ".join(text.split()) for text in plain),
            " ".join(chapter.split()),
        )
        for number, message in enumerate(messages, start=1):
            self.assertTrue(message.startswith("«§ 2. Молекулы»"))
            self.assertIn(f"часть {number} из 3", message.lower())
        self.assertIn("начало главы", messages[0].lower())
        self.assertIn("конец главы", messages[-1].lower())

        # Кнопки возврата — только под последней частью.
        self.assertIsNone(
            update.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
        )
        self.assertIsNone(sent_markups(context)[0])
        last_buttons = sent_markups(context)[1].inline_keyboard[0]
        self.assertEqual(
            [button.callback_data for button in last_buttons],
            ["nav_back", "main_menu"],
        )
        self.assertEqual([button.text for button in last_buttons], ["Назад", "В меню"])

    async def test_back_from_full_chapter_returns_to_its_topic(self):
        update = callback_update("full_chapter:0")
        context = callback_context({
            "class_user": 7,
            "first_name": "Саша",
            "topic_list": [{"id": 9, "title": "Молекулы"}],
        })
        with patch.object(
            topic_menu,
            "_read_full_chapter_text",
            new=AsyncMock(return_value=("Текст", None, False)),
        ):
            await topic_menu.show_full_chapter(update, context)

        update.callback_query.data = "nav_back"
        await nav.go_back(update, context)

        text = update.callback_query.edit_message_text.await_args.args[0]
        self.assertIn("Тема: Молекулы", text)
        self.assertEqual(context.user_data["nav_stack"][-1]["screen"], "topic")

    async def test_empty_context_explains_and_skips_model(self):
        """Пустой текст главы: «не нашёл» + возврат, модель не тронута."""
        update = callback_update("full_chapter:1")
        context = callback_context({"topic_list": [dict(topic) for topic in TOPICS]})
        calls, ask = llm_counter()
        with (
            patch.object(
                topic_menu, "get_topic_context", new=AsyncMock(return_value="")
            ),
            patch.object(topic_menu.llm, "ask", new=ask),
        ):
            result = await topic_menu.show_full_chapter(update, context)

        self.assertEqual(result, MAIN_MENU)
        self.assertEqual(
            update.callback_query.edit_message_text.await_args.args[0],
            "Не нашёл текст главы в учебнике",
        )
        self.assertEqual(
            [button.callback_data for button in screen_buttons(update)],
            ["nav_back", "main_menu"],
        )
        self.assertEqual(calls["count"], 0)
        context.bot.send_message.assert_not_awaited()

    async def test_short_chapter_is_one_message_without_caption(self):
        """Короткая глава уходит одним сообщением, без «Часть 1 из 1»."""
        chapter = "Вещество состоит из мельчайших частиц — молекул и атомов."
        update = callback_update("full_chapter:1")
        context = callback_context({"topic_list": [dict(topic) for topic in TOPICS]})
        calls, ask = llm_counter()
        with (
            patch.object(
                topic_menu, "get_topic_context", new=AsyncMock(return_value=chapter)
            ),
            patch.object(topic_menu.llm, "ask", new=ask),
        ):
            await topic_menu.show_full_chapter(update, context)

        text = update.callback_query.edit_message_text.await_args.args[0]
        self.assertIn(chapter, text)
        self.assertIn("глава целиком", text)
        self.assertNotIn("Часть 1 из 1", text)
        self.assertEqual(
            [button.callback_data for button in screen_buttons(update)],
            ["nav_back", "main_menu"],
        )
        self.assertEqual(calls["count"], 0)
        context.bot.send_message.assert_not_awaited()

    async def test_slow_read_is_cut_by_timeout(self):
        """Чтение дольше бюджета: текст об ошибке и кнопки, не зависание."""
        update = callback_update("full_chapter:1")
        context = callback_context({"topic_list": [dict(topic) for topic in TOPICS]})

        async def slow_context(*args, **kwargs):
            await asyncio.sleep(2)
            return "Текст главы"

        started = time.perf_counter()
        with (
            patch.object(topic_menu, "FULL_CHAPTER_TIMEOUT_SECONDS", 0.2),
            patch.object(
                topic_menu, "get_topic_context", new=AsyncMock(side_effect=slow_context)
            ),
        ):
            result = await topic_menu.show_full_chapter(update, context)
        elapsed = time.perf_counter() - started

        self.assertLess(elapsed, 1.0)
        self.assertEqual(result, MAIN_MENU)
        self.assertEqual(
            update.callback_query.edit_message_text.await_args.args[0],
            topic_menu.FULL_CHAPTER_ERROR_TEXT,
        )
        self.assertEqual(
            [button.callback_data for button in screen_buttons(update)],
            ["nav_back", "main_menu"],
        )


class SplitterTests(unittest.TestCase):
    def test_parts_never_break_words_and_keep_text(self):
        """Сплошной абзац без пустых строк: части режутся по словам."""
        text = (SENTENCE * (9000 // len(SENTENCE) + 1))[:9000]
        parts = topic_menu._split_full_chapter(text)

        self.assertEqual("".join(parts), text)
        self.assertEqual(len(parts), 3)
        for part in parts:
            self.assertLessEqual(len(part), topic_menu.FULL_CHAPTER_PART_CHARS)
        for current, following in zip(parts, parts[1:]):
            self.assertFalse(
                current[-1].isalnum() and following[0].isalnum(),
                "часть оборвана на полуслове",
            )


def write_book(directory: Path, pages: list[tuple[int, list[str]]]) -> Path:
    """book.md в формате конвертера: маркер страницы, текст, ссылки на рисунки."""
    chunks = [
        f"## Страница {number}\n\n" + "\n".join(lines) for number, lines in pages
    ]
    path = Path(directory) / "book.md"
    path.write_text("\n\n".join(chunks) + "\n", encoding="utf-8")
    return path


PHYSICS_PAGES = [
    (
        46,
        [
            "46",
            "ГЛАВА 2. Строение вещества",
            "Вещество состоит из мельчайших частиц, между которыми",
            "есть промежутки.",
            "",
            "Молекулы непрерывно движутся и взаимодействуют друг с",
            "другом.",
            "§11 СТРОЕНИЕ ВЕЩЕСТВА",
            "",
            "![рис. 46.1](img/page_46_1.jpeg)",
            "![рис. 46.2](img/page_46_2.jpeg)",
        ],
    ),
    (
        47,
        [
            "47",
            "ГЛАВА 2. Строение вещества",
            "Продолжение главы.",
            "",
            "![рис. 47.1](img/page_47_1.jpeg)",
        ],
    ),
    (
        48,
        [
            "48",
            "§12 МОЛОКУЛЫ И АТОМЫ",
            "Текст следующего параграфа.",
        ],
    ),
]


class MarkdownChapterExtractionTests(unittest.TestCase):
    """Глава читается из book.md: строки, пустые строки и ссылки на рисунки."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.root = Path(self._directory.name)
        self.md_path = write_book(self.root, PHYSICS_PAGES)

    def tearDown(self):
        self._directory.cleanup()

    def test_chapter_text_keeps_lines_paragraphs_and_images(self):
        text = topic_context.extract_chapter_text(
            self.md_path, "§ 11. Строение вещества"
        )

        self.assertTrue(text.startswith("§ 11. Строение вещества\n\n"))
        # Переносы строк и пустая строка между абзацами — как в MD.
        self.assertIn(
            "Вещество состоит из мельчайших частиц, между которыми\nесть промежутки.",
            text,
        )
        self.assertIn("промежутки.\n\nМолекулы непрерывно", text)
        self.assertIn("Продолжение главы.", text)
        self.assertIn("![рис. 46.1](img/page_46_1.jpeg)", text)
        self.assertIn("![рис. 47.1](img/page_47_1.jpeg)", text)

    def test_chapter_stops_before_next_paragraph_and_drops_headers(self):
        text = topic_context.extract_chapter_text(
            self.md_path, "§ 11. Строение вещества"
        )

        self.assertNotIn("## Страница", text)
        self.assertNotIn("ГЛАВА 2", text)
        self.assertNotIn("МОЛОКУЛЫ", text)
        self.assertNotIn("Текст следующего параграфа.", text)
        self.assertNotIn("\n46\n", text)

    def test_unknown_title_returns_empty_text(self):
        self.assertEqual(
            topic_context.extract_chapter_text(self.md_path, "§ 99. Такой темы нет"),
            "",
        )

    def test_missing_md_returns_empty_text(self):
        missing = self.root / "нет-такого.md"
        self.assertEqual(
            topic_context.extract_chapter_text(missing, "§ 11. Строение вещества"), ""
        )


class FullChapterFromMarkdownTests(unittest.IsolatedAsyncioTestCase):
    """Кнопка берёт главу из MD: абзацы, заголовки и фотографии рисунков."""

    async def test_two_image_links_send_two_photos_and_no_markdown(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "img").mkdir()
            first = root / "img" / "page_46_1.jpeg"
            second = root / "img" / "page_46_2.jpeg"
            first.write_bytes(b"one")
            second.write_bytes(b"two")
            chapter = (
                "§ 1. ЧТО ИЗУЧАЕТ ФИЗИКА\n\n"
                "Первый абзац с рисунком.\n\n"
                "![рис. 46.1](img/page_46_1.jpeg)\n\n"
                "Второй абзац главы.\n\n"
                "![рис. 46.2](img/page_46_2.jpeg)"
            )
            update = callback_update("full_chapter:0")
            context = callback_context(
                {"topic_list": [dict(topic) for topic in TOPICS], "topic_textbook_id": 7}
            )
            source = topic_context.FullChapter(chapter, root, root / "book.md")
            lookup = AsyncMock(return_value=source)
            with (
                patch.object(topic_menu, "get_full_chapter", new=lookup),
                patch.object(topic_menu, "get_topic_context", new=AsyncMock()) as cached,
            ):
                result = await topic_menu.show_full_chapter(update, context)

            self.assertEqual(result, MAIN_MENU)
            lookup.assert_awaited_once()
            self.assertEqual(
                lookup.await_args.args, (10, "§ 1. Что изучает физика", 7)
            )
            cached.assert_not_awaited()

            html = update.callback_query.edit_message_text.await_args.args[0]
            self.assertNotIn("![", html)
            self.assertNotIn("page_46_1.jpeg", html)
            # Абзацы в HTML разделены пустой строкой, а не склеены.
            self.assertIn("Первый абзац с рисунком.\n\nВторой абзац главы.", html)

            calls = photo_calls(context)
            self.assertEqual(len(calls), 2)
            self.assertEqual(
                [Path(call.kwargs["photo"]) for call in calls], [first, second]
            )
            self.assertEqual(
                [call.kwargs["caption"] for call in calls],
                ["Рис. 46.1", "Рис. 46.2"],
            )

    async def test_missing_md_logs_and_falls_back_to_cache_without_photos(self):
        update = callback_update("full_chapter:1")
        context = callback_context(
            {"topic_list": [dict(topic) for topic in TOPICS], "topic_textbook_id": 7}
        )
        book_dir = AsyncMock(return_value=Path("."))
        with (
            patch.object(
                topic_menu,
                "get_full_chapter",
                new=AsyncMock(return_value=topic_context.FullChapter()),
            ),
            patch.object(
                topic_menu,
                "get_topic_context",
                new=AsyncMock(return_value="Текст главы из кэша."),
            ) as cached,
            patch.object(topic_menu, "_book_md_dir", new=book_dir),
            self.assertLogs("handlers.topic_menu", level="INFO") as logs,
        ):
            result = await topic_menu.show_full_chapter(update, context)

        self.assertEqual(result, MAIN_MENU)
        cached.assert_awaited_once()
        book_dir.assert_not_awaited()
        self.assertTrue(
            any("MD" in message for message in logs.output),
            "в лог должно попасть честное сообщение об отсутствии MD",
        )
        self.assertIn(
            "Текст главы из кэша.",
            update.callback_query.edit_message_text.await_args.args[0],
        )
        context.bot.send_photo.assert_not_awaited()


class HeadingTitleValidationTests(unittest.TestCase):
    def test_extract_rejects_number_only_foreign_title(self):
        """Одинаковый номер без названия не даёт текст чужого параграфа."""
        with tempfile.TemporaryDirectory() as directory:
            md_path = write_book(
                Path(directory),
                [
                    (
                        1,
                        [
                            "§ 12. Температура воздуха на разных широтах",
                            "Молекулы и атомы — частицы в чужом тексте.",
                        ],
                    )
                ],
            )
            text = topic_context.extract_chapter_text(
                md_path, "§ 12. Молекулы и атомы"
            )

        self.assertEqual(text, "")

    def test_extract_keeps_broken_heading(self):
        """Две строки разорванного заголовка образуют один настоящий заголовок."""
        title = "§ 13. Нанотехнологии и их применение"
        with tempfile.TemporaryDirectory() as directory:
            md_path = write_book(
                Path(directory),
                [
                    (
                        1,
                        [
                            "13",
                            "НАНОТЕХНОЛОГИИ",
                            "И ИХ ПРИМЕНЕНИЕ §13",
                            "",
                            "Текст главы о нанотехнологиях.",
                            "§ 14. Следующая глава",
                        ],
                    )
                ],
            )
            text = topic_context.extract_chapter_text(md_path, title)

        self.assertEqual(text, f"{title}\n\nТекст главы о нанотехнологиях.")


class FullChapterResolutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_chapter_no_longest_pick(self):
        """Без id учебник выбирается по теме, а не по длине чужого текста."""
        title = "§ 12. Молекулы и атомы"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            physics_pdf = root / "physics.pdf"
            geography_pdf = root / "geography.pdf"
            physics_pdf.with_suffix(".md").write_text(
                "## Страница 1\n\n"
                "§ 12. Молекулы и атомы\n\n"
                "Атомы физики.\n\n"
                "§ 13. Следующая тема\n",
                encoding="utf-8",
            )
            geography_pdf.with_suffix(".md").write_text(
                "## Страница 1\n\n"
                "§ 12. Молекулы и атомы\n\n"
                + ("Длинный чужой текст географии.\n" * 300)
                + "\n§ 13. Следующая тема\n",
                encoding="utf-8",
            )
            db_path = root / "topics.db"
            with patch.object(textbook_crud, "DB_PATH", str(db_path)):
                await textbook_crud.ensure_tables()
                physics_id = await textbook_crud.add_textbook(
                    77,
                    {"subject": "Физика", "title": "Физика", "local_path": str(physics_pdf)},
                )
                geography_id = await textbook_crud.add_textbook(
                    77,
                    {"subject": "География", "title": "География", "local_path": str(geography_pdf)},
                )
                await textbook_crud.add_topics(physics_id, [title])
                await textbook_crud.add_topics(
                    geography_id, ["§ 12. Температура воздуха"]
                )
                chapter = await topic_context.get_full_chapter(77, title)

        self.assertIn("Атомы физики.", chapter.text)
        self.assertNotIn("Длинный чужой текст", chapter.text)

    async def test_full_chapter_reported_case_physics_12(self):
        """Реальный § 12 физики не извлекается из MD географии."""
        title = "§ 12. Молекулы и атомы"
        root = Path(__file__).resolve().parents[1]
        books = sorted((root / "storage" / "books").glob("*/67fa38b5b102.md"))
        if not books:
            self.skipTest("нет локального MD учебника географии")
        geography_md = books[0]
        student_id = int(geography_md.parent.name)

        self.assertEqual(topic_context.extract_chapter_text(geography_md, title), "")
        chapter = await topic_context.get_full_chapter(student_id, title, 1)

        self.assertGreater(len(chapter.text), 7000)
        self.assertTrue(chapter.text.startswith(f"{title}\n\nАтомы"))


class TopicContextCacheBookTests(unittest.IsolatedAsyncioTestCase):
    async def test_topic_context_cache_is_per_textbook(self):
        """Старый кэш архивируется, а новые записи не смешивают учебники."""
        title = "§ 12. Молекулы и атомы"
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "context-cache.db"
            with closing(sqlite3.connect(db_path)) as db:
                db.executescript(
                    """
                    CREATE TABLE topic_context_cache (
                        user_id INTEGER NOT NULL,
                        topic_title TEXT NOT NULL,
                        text TEXT NOT NULL,
                        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY(user_id, topic_title)
                    );
                    INSERT INTO topic_context_cache (user_id, topic_title, text)
                    VALUES (42, '§ 12. Молекулы и атомы', 'старый отравленный кэш');
                    """
                )
                db.commit()
            with patch.object(textbook_crud, "DB_PATH", str(db_path)):
                self.assertIsNone(await topic_context._read_cached(42, 1, title))
                await topic_context._write_cached(42, 1, title, "текст физики")
                await topic_context._write_cached(42, 15, title, "текст географии")
                self.assertEqual(
                    await topic_context._read_cached(42, 1, title), "текст физики"
                )
                self.assertEqual(
                    await topic_context._read_cached(42, 15, title), "текст географии"
                )
                with closing(sqlite3.connect(db_path)) as db:
                    db.execute(
                        """
                        INSERT INTO topic_context_cache (user_id, topic_title, text)
                        VALUES (?, ?, ?)
                        """,
                        (42, "§ 99. Только старый процесс", "строка с id 0"),
                    )
                    db.commit()
                self.assertIsNone(
                    await topic_context._read_cached(42, 1, "§ 99. Только старый процесс")
                )

            with closing(sqlite3.connect(db_path)) as db:
                tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
                columns = {
                    row[1] for row in db.execute("PRAGMA table_info(topic_context_cache)")
                }

        self.assertIn("topic_context_cache_legacy_20261130", tables)
        self.assertIn("textbook_id", columns)


class TopicRowsTests(unittest.IsolatedAsyncioTestCase):
    async def test_topics_rows_include_textbook_id(self):
        """Строка темы несёт id учебника для независимого выбора параграфа."""
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "topics.db"
            with patch.object(textbook_crud, "DB_PATH", str(db_path)):
                await textbook_crud.ensure_tables()
                textbook_id = await textbook_crud.add_textbook(
                    42, {"subject": "Физика", "title": "Физика"}
                )
                await textbook_crud.add_topics(textbook_id, ["§ 12. Молекулы и атомы"])
                rows = await textbook_crud.get_topics_with_progress(42, textbook_id)

        self.assertEqual(rows[0]["textbook_id"], textbook_id)


class FullChapterTopicBookTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_chapter_uses_topic_book_over_stale_user_data(self):
        """Кнопка берёт id из строки темы, а не оставшийся id прошлого предмета."""
        title = "§ 12. Молекулы и атомы"
        update = callback_update("full_chapter:0")
        context = callback_context(
            {
                "topic_list": [
                    {"id": 12, "title": title, "done": False, "textbook_id": 1}
                ],
                "topic_textbook_id": 15,
            }
        )
        source = topic_context.FullChapter(f"{title}\n\nАтомы физики.")
        lookup = AsyncMock(return_value=source)
        with (
            patch.object(topic_menu, "get_full_chapter", new=lookup),
            patch.object(topic_menu, "get_topic_context", new=AsyncMock()) as cached,
        ):
            result = await topic_menu.show_full_chapter(update, context)

        self.assertEqual(result, MAIN_MENU)
        self.assertEqual(lookup.await_args.args, (10, title, 1))
        cached.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
