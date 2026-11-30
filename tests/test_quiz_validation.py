"""Проверки структуры викторины до записи в хранилище."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from config.states import GET_VICTOR_ANSWER, GET_VICTOR_TOPIC
from handlers import victorina_handlers as quiz


def valid_questions(count=5):
    """Вернуть указанное число независимых валидных вопросов."""
    return [
        {
            "question": f"Вопрос {number}",
            "answers": ["А", "Б", "В", "Г"],
            "correct_answer": "А",
        }
        for number in range(1, count + 1)
    ]


def raw_quiz(questions):
    """Сериализовать вопросы в формат ответа модели."""
    return json.dumps({"victorina": questions}, ensure_ascii=False)


def quiz_update():
    """Собрать update с темой и заглушкой ответа пользователю."""
    return SimpleNamespace(
        effective_message=SimpleNamespace(
            text="История", reply_text=AsyncMock()
        ),
        effective_chat=SimpleNamespace(id=10),
    )


def quiz_context():
    """Собрать контекст без подключения к хранилищу и внешним сервисам."""
    return SimpleNamespace(
        user_data={"class_user": 5},
        bot=SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(id=99)),
            delete_message=AsyncMock(),
        ),
    )


class QuizValidationTests(unittest.IsolatedAsyncioTestCase):
    async def run_quiz(self, raw_answer):
        """Выполнить обработчик с подменёнными чтением, моделью и записью."""
        update = quiz_update()
        context = quiz_context()
        create_victorina = AsyncMock()
        ask_question = AsyncMock(return_value=GET_VICTOR_ANSWER)
        with (
            patch.object(
                quiz, "get_victorina", new=AsyncMock(return_value=None)
            ),
            patch.object(
                quiz.llm, "ask", new=AsyncMock(return_value=raw_answer)
            ),
            patch.object(quiz, "create_victorina", new=create_victorina),
            patch.object(quiz, "ask_question", new=ask_question),
        ):
            result = await quiz.victor_asver(update, context)
        return result, update, create_victorina, ask_question

    async def assert_rejected(self, raw_answer):
        """Проверить отказ без записи и возврат к вводу темы."""
        result, update, create_victorina, ask_question = await self.run_quiz(
            raw_answer
        )
        self.assertEqual(result, GET_VICTOR_TOPIC)
        create_victorina.assert_not_awaited()
        ask_question.assert_not_awaited()
        update.effective_message.reply_text.assert_awaited_once()

    async def test_markdown_wrapper_is_rejected(self):
        """Ответ в markdown-обёртке не сохраняется."""
        wrapped = "```json\n" + raw_quiz(valid_questions()) + "\n```"
        await self.assert_rejected(wrapped)

    async def test_four_questions_are_rejected(self):
        """Четыре вопроса вместо пяти не сохраняются."""
        await self.assert_rejected(raw_quiz(valid_questions(count=4)))

    async def test_correct_answer_outside_options_is_rejected(self):
        """Правильный ответ вне списка вариантов не сохраняется."""
        questions = valid_questions()
        questions[2]["correct_answer"] = "Д"
        await self.assert_rejected(raw_quiz(questions))

    async def test_valid_quiz_is_saved_once(self):
        """Пять корректных вопросов дают ровно один вызов записи."""
        result, _, create_victorina, ask_question = await self.run_quiz(
            raw_quiz(valid_questions())
        )
        self.assertEqual(result, GET_VICTOR_ANSWER)
        create_victorina.assert_awaited_once()
        ask_question.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
