"""Проверки компактного payload и защиты ответа викторины."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from config.states import GET_VICTOR_ANSWER
from handlers import victorina_handlers as quiz


class CallbackPayloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_payload_is_short_for_cyrillic_answers(self):
        """Вариант из 32 кириллических букв даёт payload короче 64 байт."""
        answers = [letter * 32 for letter in "АБВГ"]
        context = SimpleNamespace(
            user_data={
                "question_list": [
                    {
                        "question": "Вопрос",
                        "answers": answers,
                        "correct_answer": answers[0],
                    }
                ],
                "num_quest": 0,
            },
            bot=SimpleNamespace(send_message=AsyncMock()),
        )
        update = SimpleNamespace(
            callback_query=None,
            effective_chat=SimpleNamespace(id=10),
        )

        result = await quiz.ask_question(update, context)

        self.assertEqual(result, GET_VICTOR_ANSWER)
        sent = context.bot.send_message.await_args.kwargs
        rows = sent["reply_markup"].inline_keyboard
        payloads = [button.callback_data for row in rows for button in row]
        self.assertEqual(payloads, ["v:0:0.", "v:0:1.", "v:0:2.", "v:0:3."])
        for payload in payloads:
            with self.subTest(payload=payload):
                self.assertLess(len(payload.encode("utf-8")), 64)

    async def test_other_question_number_does_not_increase_win(self):
        """Payload чужого номера вопроса игнорируется без изменения win."""
        question = {
            "question": "Вопрос",
            "answers": ["А", "Б", "В", "Г"],
            "correct_answer": "А",
        }
        query = SimpleNamespace(
            data="v:0:0.",
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
            message=SimpleNamespace(id=55),
        )
        update = SimpleNamespace(
            callback_query=query,
            effective_chat=SimpleNamespace(id=10),
        )
        context = SimpleNamespace(
            user_data={
                "question_list": [question, dict(question)],
                "num_quest": 1,
                "win": 2,
                "wrong_answers": [],
            },
            bot=SimpleNamespace(
                delete_message=AsyncMock(), send_message=AsyncMock()
            ),
        )

        result = await quiz.get_ansver(update, context)

        self.assertEqual(result, GET_VICTOR_ANSWER)
        self.assertEqual(context.user_data["win"], 2)
        self.assertEqual(context.user_data["num_quest"], 1)
        query.edit_message_text.assert_not_awaited()
        context.bot.delete_message.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
