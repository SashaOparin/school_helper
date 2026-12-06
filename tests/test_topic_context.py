"""Офлайн-проверки контекста учебника и его передачи в режимы."""

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pymupdf

from config.states import BOOK_PDF, GET_KONTROL_ANSWER, GET_VICTOR_ANSWER
from handlers import book_upload
from handlers import gpt_handlers as assistant
from handlers import trening_handlers as control
from handlers import victorina_handlers as quiz
from services import llm, topic_context


def _write_pdf(path: Path) -> None:
    """Создать валидный временный PDF, безопасно закрываемый в Windows."""
    with pymupdf.open() as document:
        document.new_page()
        document.save(path)


class TopicContextTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(
            topic_context.textbook_crud,
            "DB_PATH",
            str(Path(self.temp_dir.name) / "context-cache.db"),
        )
        self.db_patch.start()

    async def asyncTearDown(self):
        self.db_patch.stop()
        self.temp_dir.cleanup()

    async def test_reads_latest_book_md_without_conversion(self):
        """MD последнего учебника читается напрямую, без PDF-конвертации."""
        with tempfile.TemporaryDirectory() as directory:
            old_pdf = Path(directory) / "old.pdf"
            pdf_path = Path(directory) / "physics.pdf"
            _write_pdf(old_pdf)
            _write_pdf(pdf_path)
            pdf_path.with_suffix(".md").write_text(
                "## Страница 1\n\n"
                "§ 11. Строение вещества\n"
                "Молекулы находятся в непрерывном движении.\n\n"
                "## Страница 2\n\nСледующая страница.\n",
                encoding="utf-8",
            )
            books = [
                {"id": 1, "local_path": str(old_pdf)},
                {"id": 2, "local_path": str(pdf_path)},
            ]
            convert = AsyncMock()
            with (
                patch.object(
                    topic_context.textbook_crud,
                    "get_textbooks",
                    new=AsyncMock(return_value=books),
                ),
                patch.object(topic_context.book_to_md, "convert", new=convert),
            ):
                result = await topic_context.get_topic_context(
                    100000001, "§ 11. Строение вещества"
                )

        self.assertIn("Молекулы находятся", result)
        self.assertNotIn("Следующая страница", result)
        convert.assert_not_awaited()

    async def test_toc_fragment_with_dots_is_skipped(self):
        """Пунктирная строка оглавления не считается главой."""
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "physics.pdf"
            _write_pdf(pdf_path)
            pdf_path.with_suffix(".md").write_text(
                "## Страница 1\n\n"
                "Содержание\n"
                "§ 11. Строение вещества . . . . . . . . . . 15\n"
                "§ 12. Другая тема . . . . . . . . . . 20\n"
                "§ 13. Третья тема . . . . . . . . . . 25\n\n"
                "## Страница 12\n\n"
                "§ 11. Строение вещества\n"
                "Молекулы находятся в непрерывном движении.\n",
                encoding="utf-8",
            )
            with patch.object(
                topic_context.textbook_crud,
                "get_textbooks",
                new=AsyncMock(
                    return_value=[{"id": 2, "local_path": str(pdf_path)}]
                ),
            ):
                result = await topic_context.get_topic_context(
                    7, "§ 11. Строение вещества"
                )

        self.assertIn("Молекулы находятся", result)
        self.assertNotIn(". . .", result[:200])

    async def test_longest_section_is_selected(self):
        """Из нескольких вхождений заголовка выбирается самый длинный."""
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "physics.pdf"
            _write_pdf(pdf_path)
            long_text = "Длинный фрагмент главы. " * 60
            pdf_path.with_suffix(".md").write_text(
                "## Страница 12\n\n"
                "§ 11. Строение вещества\n"
                "Короткий фрагмент.\n\n"
                "## Страница 20\n\n"
                "§ 11. Строение вещества\n"
                f"{long_text}\n",
                encoding="utf-8",
            )
            with patch.object(
                topic_context.textbook_crud,
                "get_textbooks",
                new=AsyncMock(
                    return_value=[{"id": 2, "local_path": str(pdf_path)}]
                ),
            ):
                result = await topic_context.get_topic_context(
                    7, "§ 11. Строение вещества"
                )

        self.assertIn(long_text[:200], result)
        self.assertNotIn("Короткий фрагмент", result)
        self.assertGreater(len(result), 1000)

    async def test_missing_md_is_converted_once_and_reused(self):
        """Конвертер создаёт MD с именем PDF, повторный запрос его переиспользует."""
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "physics.pdf"
            _write_pdf(pdf_path)

            async def fake_convert(source, out_dir):
                generated = Path(out_dir) / "book.md"
                generated.write_text(
                    "## Страница 1\n\n"
                    "§ 11. Строение вещества\n"
                    "Молекулы и атомы движутся.\n",
                    encoding="utf-8",
                )
                return {"md_path": str(generated), "pages": 1, "ocr_pages": 0}

            convert = AsyncMock(side_effect=fake_convert)
            with (
                patch.object(
                    topic_context.textbook_crud,
                    "get_textbooks",
                    new=AsyncMock(
                        return_value=[{"id": 2, "local_path": str(pdf_path)}]
                    ),
                ),
                patch.object(topic_context.book_to_md, "convert", new=convert),
            ):
                first = await topic_context.get_topic_context(
                    7, "§ 11. Строение вещества"
                )
                second = await topic_context.get_topic_context(
                    7, "§ 11. Строение вещества"
                )
                md_exists = pdf_path.with_suffix(".md").is_file()
                legacy_md_exists = (Path(directory) / "book.md").exists()

        self.assertEqual(first, second)
        self.assertIn("Молекулы и атомы", first)
        self.assertEqual(convert.await_count, 1)
        self.assertTrue(md_exists)
        self.assertFalse(legacy_md_exists)

    async def test_falls_back_to_title_without_section_number(self):
        """Если полного заголовка нет, ищется название после «§ N.»."""
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "physics.pdf"
            _write_pdf(pdf_path)
            pdf_path.with_suffix(".md").write_text(
                "## Страница 1\n\n"
                "Строение вещества\n"
                "Все вещества состоят из молекул.\n",
                encoding="utf-8",
            )
            extract = Mock(return_value="")
            with (
                patch.object(
                    topic_context.textbook_crud,
                    "get_textbooks",
                    new=AsyncMock(
                        return_value=[{"id": 2, "local_path": str(pdf_path)}]
                    ),
                ),
                patch.object(topic_context.book_store, "extract_chapter", new=extract),
            ):
                result = await topic_context.get_topic_context(
                    7, "§ 11. Строение вещества"
                )

        self.assertIn("состоят из молекул", result)
        extract.assert_not_called()

    async def test_falls_back_to_section_number_only(self):
        """Последняя MD-попытка ищет короткий заголовок «§ N»."""
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "physics.pdf"
            _write_pdf(pdf_path)
            pdf_path.with_suffix(".md").write_text(
                "## Страница 1\n\n"
                "§ 11\n"
                "Молекулы являются мельчайшими частицами вещества.\n",
                encoding="utf-8",
            )
            extract = Mock(return_value="")
            with (
                patch.object(
                    topic_context.textbook_crud,
                    "get_textbooks",
                    new=AsyncMock(
                        return_value=[{"id": 2, "local_path": str(pdf_path)}]
                    ),
                ),
                patch.object(topic_context.book_store, "extract_chapter", new=extract),
            ):
                result = await topic_context.get_topic_context(
                    7, "§ 11. Строение вещества"
                )

        self.assertIn("мельчайшими частицами", result)
        extract.assert_not_called()

    async def test_uses_pdf_text_layer_when_md_has_no_section(self):
        """Если MD не дал фрагмент, читается глава из текстового слоя PDF."""
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "physics.pdf"
            _write_pdf(pdf_path)
            pdf_path.with_suffix(".md").write_text(
                "## Страница 1\n\nДругая тема.\n", encoding="utf-8"
            )
            extract = Mock(
                return_value="Строение вещества. Молекулы движутся непрерывно."
            )
            with (
                patch.object(
                    topic_context.textbook_crud,
                    "get_textbooks",
                    new=AsyncMock(
                        return_value=[{"id": 2, "local_path": str(pdf_path)}]
                    ),
                ),
                patch.object(topic_context.book_store, "extract_chapter", new=extract),
            ):
                result = await topic_context.get_topic_context(
                    7, "§ 11. Строение вещества", max_chars=1234
                )

        self.assertIn("Молекулы движутся", result)
        extract.assert_called_once_with(
            pdf_path, "§ 11. Строение вещества", max_chars=sys.maxsize
        )

    async def test_unavailable_text_is_empty_result_not_exception(self):
        """Ошибки чтения/конвертации дают обычный пустой контекст."""
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "physics.pdf"
            _write_pdf(pdf_path)
            convert = AsyncMock(side_effect=OSError("conversion failed"))
            extract = Mock(side_effect=ValueError("PDF unavailable"))
            with (
                patch.object(
                    topic_context.textbook_crud,
                    "get_textbooks",
                    new=AsyncMock(
                        return_value=[{"id": 2, "local_path": str(pdf_path)}]
                    ),
                ),
                patch.object(topic_context.book_to_md, "convert", new=convert),
                patch.object(topic_context.book_store, "extract_chapter", new=extract),
                patch.object(topic_context.logger, "warning"),
            ):
                result = await topic_context.get_topic_context(
                    7, "§ 11. Строение вещества"
                )

        self.assertEqual(result, "")
        convert.assert_awaited_once()
        extract.assert_called_once()

    async def test_section_17000_chars_is_returned_verbatim(self):
        """Раздел до 20000 символов не сокращается и не конспектируется."""
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "physics.pdf"
            _write_pdf(pdf_path)
            prefix = "§ 11. Строение вещества\n"
            expected = prefix + "я" * (17000 - len(prefix))
            pdf_path.with_suffix(".md").write_text(
                "## Страница 1\n\n" + expected, encoding="utf-8"
            )
            ask = AsyncMock()
            with (
                patch.object(
                    topic_context.textbook_crud,
                    "get_textbooks",
                    new=AsyncMock(
                        return_value=[{"id": 2, "local_path": str(pdf_path)}]
                    ),
                ),
                patch.object(llm, "ask", new=ask),
            ):
                result = await topic_context.get_topic_context(
                    7, "§ 11. Строение вещества"
                )

        self.assertEqual(len(result), 17000)
        self.assertEqual(result, expected)
        self.assertFalse(result.startswith("[конспект по частям]"))
        ask.assert_not_awaited()

    async def test_section_25000_chars_uses_map_reduce(self):
        """Раздел 25000 символов суммируется частями 12000 с overlap 300."""
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "physics.pdf"
            _write_pdf(pdf_path)
            prefix = "§ 11. Строение вещества\n"
            source = prefix + "я" * (25000 - len(prefix))
            pdf_path.with_suffix(".md").write_text(
                "## Страница 1\n\n" + source, encoding="utf-8"
            )
            ask = AsyncMock(side_effect=["Определение.", "Формула.", "Пример."])
            with (
                patch.object(
                    topic_context.textbook_crud,
                    "get_textbooks",
                    new=AsyncMock(
                        return_value=[{"id": 2, "local_path": str(pdf_path)}]
                    ),
                ),
                patch.object(llm, "ask", new=ask),
            ):
                result = await topic_context.get_topic_context(
                    7, "§ 11. Строение вещества"
                )

        self.assertTrue(result.startswith("[конспект по частям]"))
        self.assertIn("Определение.", result)
        self.assertIn("Формула.", result)
        self.assertIn("Пример.", result)
        self.assertEqual(ask.await_count, 3)
        for call in ask.await_args_list:
            self.assertEqual(call.kwargs["reasoning_effort"], "low")
            self.assertEqual(call.kwargs["max_tokens"], 800)
            self.assertLessEqual(len(call.kwargs["user"]), 12000)
            self.assertIn("5-7", call.kwargs["system"])
        chunks = [call.kwargs["user"] for call in ask.await_args_list]
        self.assertTrue(chunks[1].startswith(chunks[0][-300:]))

    async def test_second_call_uses_sqlite_cache_without_source_reads(self):
        """Повтор той же темы не читает PDF/MD и не конвертирует учебник."""
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "physics.pdf"
            _write_pdf(pdf_path)
            pdf_path.with_suffix(".md").write_text(
                "## Страница 1\n\n"
                "§ 11. Строение вещества\nМолекулы движутся.\n",
                encoding="utf-8",
            )
            get_books = AsyncMock(
                return_value=[{"id": 2, "local_path": str(pdf_path)}]
            )
            find_section = Mock(wraps=topic_context.book_to_md.find_section)
            pdf_reads = Mock(wraps=topic_context.book_store.find_heading_page)
            convert = AsyncMock()
            with (
                patch.object(
                    topic_context.textbook_crud, "get_textbooks", new=get_books
                ),
                patch.object(
                    topic_context.book_to_md, "find_section", new=find_section
                ),
                patch.object(
                    topic_context.book_store, "find_heading_page", new=pdf_reads
                ),
                patch.object(topic_context.book_to_md, "convert", new=convert),
            ):
                first = await topic_context.get_topic_context(
                    7, "§ 11. Строение вещества"
                )
                pdf_reads_after_first = pdf_reads.call_count
                second = await topic_context.get_topic_context(
                    7, "§ 11. Строение вещества"
                )

        self.assertEqual(first, second)
        self.assertIn("Молекулы движутся", second)
        self.assertEqual(get_books.await_count, 1)
        self.assertEqual(find_section.call_count, 1)
        self.assertEqual(pdf_reads_after_first, 1)
        self.assertEqual(pdf_reads.call_count - pdf_reads_after_first, 0)
        convert.assert_not_awaited()


def _quiz_answer():
    return json.dumps(
        {
            "victorina": [
                {
                    "question": f"Вопрос {number}",
                    "answers": ["А", "Б", "В", "Г"],
                    "correct_answer": "А",
                }
                for number in range(1, 6)
            ]
        },
        ensure_ascii=False,
    )


class QuizPromptTests(unittest.IsolatedAsyncioTestCase):
    async def run_quiz(self, fragment):
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=42),
            effective_message=SimpleNamespace(
                text="§ 11. Строение вещества", reply_text=AsyncMock()
            ),
            effective_chat=SimpleNamespace(id=10),
        )
        context = SimpleNamespace(
            user_data={"class_user": 7},
            bot=SimpleNamespace(
                send_message=AsyncMock(return_value=SimpleNamespace(id=99)),
                delete_message=AsyncMock(),
            ),
        )
        ask = AsyncMock(return_value=_quiz_answer())
        get_context = AsyncMock(return_value=fragment)
        with (
            patch.object(quiz, "get_victorina", new=AsyncMock(return_value=None)),
            patch.object(quiz, "create_victorina", new=AsyncMock()),
            patch.object(
                quiz, "ask_question", new=AsyncMock(return_value=GET_VICTOR_ANSWER)
            ),
            patch.object(quiz.llm, "ask", new=ask),
            patch.object(quiz, "get_topic_context", new=get_context, create=True),
        ):
            result = await quiz.victor_asver(update, context)
        self.assertEqual(result, GET_VICTOR_ANSWER)
        return ask, get_context

    async def test_quiz_prompt_contains_textbook_fragment(self):
        """Викторина получает фрагмент и требование опираться только на него."""
        fragment = "Строение вещества. " + "Молекулы движутся. " * 12
        ask, get_context = await self.run_quiz(fragment)

        system = ask.await_args.kwargs["system"]
        self.assertIn("Материал из учебника (фрагмент):\n", system)
        self.assertIn(fragment[:100], system)
        self.assertIn(
            "Опирайся только на этот фрагмент; если чего-то нет — "
            "скажи, что в учебнике этого не найдено",
            system,
        )
        self.assertGreaterEqual(ask.await_args.kwargs["max_tokens"], 3000)
        get_context.assert_awaited_once_with(42, "§ 11. Строение вещества")

    async def test_quiz_prompt_is_unchanged_without_textbook_context(self):
        """Пустой контекст не добавляет блок и сохраняет прежний промпт."""
        ask, _ = await self.run_quiz("")
        expected = (
            "Сделай викторину за 7 класс на тему, которую скажет "
            "пользователь. В викторине должно быть пять вопросов.Ответы должны "
            "быть не более 32 символов. Формат ответа должен быть следующий:"
            + '{"victorina":[{"question":"...", "answers":["...","...","...","..."], "correct_answer":".."}]}'
            + "\nНИЧЕГО КРОМЕ ЭТОГО НЕ ПИШИ"
        )

        self.assertEqual(ask.await_args.kwargs["system"], expected)
        self.assertNotIn("Материал из учебника", ask.await_args.kwargs["user"])
        self.assertEqual(ask.await_args.kwargs["max_tokens"], 3000)


class ControlPromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_both_control_prompts_contain_context_and_keep_limits(self):
        """Вопросы и ответы контрольной опираются на один фрагмент учебника."""
        fragment = "Строение вещества. Молекулы и атомы."
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=42),
            effective_message=SimpleNamespace(text="Другая тема"),
            effective_chat=SimpleNamespace(id=10),
        )
        context = SimpleNamespace(
            user_data={"class_user": 7, "topic_title": "§ 11. Строение вещества"},
            bot=SimpleNamespace(send_message=AsyncMock()),
        )
        ask = AsyncMock(
            side_effect=["Вопрос 1;Вопрос 2", "1.<tg-spoiler>Ответ</tg-spoiler>"]
        )
        get_context = AsyncMock(return_value=fragment)
        with (
            patch.object(control.llm, "ask", new=ask),
            patch.object(control, "get_topic_context", new=get_context, create=True),
        ):
            result = await control.hp_kontrol(update, context)

        self.assertEqual(result, GET_KONTROL_ANSWER)
        self.assertEqual(ask.await_count, 2)
        for call in ask.await_args_list:
            self.assertIn("Материал из учебника (фрагмент):\n" + fragment, call.kwargs["system"])
            self.assertIn("Опирайся только на этот фрагмент", call.kwargs["system"])
        self.assertEqual(
            [call.kwargs["max_tokens"] for call in ask.await_args_list],
            [3000, 3200],
        )
        get_context.assert_awaited_once_with(42, "§ 11. Строение вещества")


class AssistantPromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_assistant_prompt_contains_context_and_keeps_limit(self):
        """Ассистент получает учебный фрагмент и прежний лимит 2500."""
        fragment = "Молекулы состоят из атомов."
        context = SimpleNamespace(
            user_data={"class_user": 7, "topic_title": "§ 11. Строение вещества"},
            bot=SimpleNamespace(edit_message_text=AsyncMock()),
        )
        ask = AsyncMock(return_value="Подумай о размерах молекул.")
        get_context = AsyncMock(return_value=fragment)
        with (
            patch.object(assistant.llm, "ask", new=ask),
            patch.object(
                assistant, "get_topic_context", new=get_context, create=True
            ),
        ):
            await assistant.generate_and_send_answer(
                context, 10, 99, "Что такое молекула?", user_id=42
            )

        system = ask.await_args.args[0]
        self.assertIn("Материал из учебника (фрагмент):\n" + fragment, system)
        self.assertIn("Опирайся только на этот фрагмент", system)
        self.assertEqual(ask.await_args.kwargs["max_tokens"], 2500)
        get_context.assert_awaited_once_with(42, "§ 11. Строение вещества")


def _upload_dialog():
    with pymupdf.open() as document:
        document.new_page()
        pdf_bytes = document.tobytes()
    telegram_file = SimpleNamespace(
        download_as_bytearray=AsyncMock(return_value=bytearray(pdf_bytes))
    )
    document = SimpleNamespace(
        file_name="physics.pdf",
        get_file=AsyncMock(return_value=telegram_file),
    )
    update = SimpleNamespace(
        effective_message=SimpleNamespace(document=document),
        effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(id=10),
    )
    context = SimpleNamespace(
        user_data={}, bot=SimpleNamespace(send_message=AsyncMock())
    )
    return update, context


class BookUploadConversionTests(unittest.IsolatedAsyncioTestCase):
    async def test_text_pdf_is_converted_and_reported_ready(self):
        """После save_pdf MD создаётся рядом и получает имя PDF-файла."""
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "physics.pdf"
            saved = {
                "path": str(pdf_path),
                "pages": 2,
                "text_pages": 2,
                "has_text": True,
            }

            async def fake_convert(source, out_dir):
                generated = Path(out_dir) / "book.md"
                generated.write_text("## Страница 1\n\nТекст", encoding="utf-8")
                return {"md_path": str(generated), "pages": 2, "ocr_pages": 0}

            convert = AsyncMock(side_effect=fake_convert)
            update, context = _upload_dialog()
            with (
                patch.object(book_upload, "save_pdf", new=AsyncMock(return_value=saved)),
                patch.object(
                    book_upload, "book_to_md", create=True
                ) as book_to_md_mock,
                patch.dict(os.environ, {"ADMIN_IDS": "42"}),
            ):
                book_to_md_mock.convert = convert
                result = await book_upload.handle_book_document(update, context)

            message_text = context.bot.send_message.await_args.kwargs["text"]
            md_exists = pdf_path.with_suffix(".md").is_file()
            legacy_md_exists = (Path(directory) / "book.md").exists()

        self.assertEqual(result, BOOK_PDF)
        self.assertIn("Учебник сохранён: 2 страниц; текст готов", message_text)
        convert.assert_awaited_once_with(pdf_path, pdf_path.parent)
        self.assertTrue(md_exists)
        self.assertFalse(legacy_md_exists)

    async def test_scan_ocr_runs_in_background_without_blocking_dialog(self):
        """Скан сразу получает статус OCR, а конвертация продолжается фоном."""
        with tempfile.TemporaryDirectory() as directory:
            pdf_path = Path(directory) / "scan.pdf"
            saved = {
                "path": str(pdf_path),
                "pages": 2,
                "text_pages": 1,
                "has_text": True,
            }
            started = asyncio.Event()
            release = asyncio.Event()
            tasks = []
            original_create_task = asyncio.create_task

            async def fake_convert(source, out_dir):
                started.set()
                await release.wait()
                generated = Path(out_dir) / "book.md"
                generated.write_text("Распознанный текст", encoding="utf-8")
                return {"md_path": str(generated), "pages": 2, "ocr_pages": 1}

            def track_task(coroutine):
                task = original_create_task(coroutine)
                tasks.append(task)
                return task

            convert = AsyncMock(side_effect=fake_convert)
            update, context = _upload_dialog()
            with (
                patch.object(book_upload, "save_pdf", new=AsyncMock(return_value=saved)),
                patch.object(book_upload.book_to_md, "convert", new=convert),
                patch.object(book_upload.asyncio, "create_task", new=track_task),
                patch.dict(os.environ, {"ADMIN_IDS": "42"}),
            ):
                try:
                    result = await book_upload.handle_book_document(update, context)
                    await asyncio.sleep(0)
                    message_text = context.bot.send_message.await_args.kwargs["text"]
                    self.assertEqual(result, BOOK_PDF)
                    self.assertIn(
                        "Учебник сохранён: 2 страниц; текст распознаётся",
                        message_text,
                    )
                    self.assertIn(
                        "Распознаю страницы без текста, это займёт время",
                        message_text,
                    )
                    self.assertTrue(started.is_set())
                    self.assertEqual(len(tasks), 1)
                    self.assertFalse(tasks[0].done())
                finally:
                    release.set()
                    await asyncio.gather(*tasks)

            self.assertTrue(pdf_path.with_suffix(".md").is_file())
        convert.assert_awaited_once_with(pdf_path, pdf_path.parent)


if __name__ == "__main__":
    unittest.main()
