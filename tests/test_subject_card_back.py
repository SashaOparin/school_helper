import re
import unittest

from telegram.ext import CallbackQueryHandler

from handlers.start_handler import _subject_card_markup
from main_tg import build_conversation_handler


def _buttons(markup):
    return [button for row in markup.inline_keyboard for button in row]


def _matches(pattern, value):
    if pattern is None:
        return False
    if isinstance(pattern, str):
        return re.fullmatch(pattern, value) is not None
    return pattern.fullmatch(value) is not None


class SubjectCardBackTests(unittest.TestCase):
    def test_active_card_has_back_button_and_four_rows(self):
        markup = _subject_card_markup(5)

        self.assertEqual(len(markup.inline_keyboard), 4)
        self.assertIn(
            ("Назад", "open_schedule"),
            [(button.text, button.callback_data) for button in _buttons(markup)],
        )

    def test_archived_card_has_restore_and_back_buttons(self):
        markup = _subject_card_markup(5, archived=True)
        buttons = [(button.text, button.callback_data) for button in _buttons(markup)]

        self.assertIn(("Вернуть в расписание", "restore_subject:5"), buttons)
        self.assertIn(("Назад", "open_schedule"), buttons)

    def test_open_schedule_callback_is_registered_in_a_state(self):
        conversation = build_conversation_handler()
        handlers = [
            handler
            for state_handlers in conversation.states.values()
            for handler in state_handlers
        ]

        self.assertTrue(
            any(
                isinstance(handler, CallbackQueryHandler)
                and _matches(handler.pattern, "open_schedule")
                for handler in handlers
            )
        )


if __name__ == "__main__":
    unittest.main()
