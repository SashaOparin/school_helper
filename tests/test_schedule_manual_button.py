"""Регистрация кнопок ручного добавления урока в ConversationHandler."""

import unittest

from telegram.ext import CallbackQueryHandler

from config.states import (
    MAIN_MENU,
    MANUAL_DAY,
    MANUAL_PREVIEW,
    MANUAL_TEXT,
    SETTINGS,
    TEMPLES,
)
from handlers.schedule import manual_add, manual_day
from main_tg import build_conversation_handler


class ScheduleManualButtonRegistrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.states = build_conversation_handler().states

    def assert_manual_add_registered(self, state):
        handlers = self.states[state]
        self.assertTrue(
            any(
                isinstance(handler, CallbackQueryHandler)
                and handler.callback is manual_add
                and handler.pattern is not None
                and handler.pattern.match("manual_add")
                for handler in handlers
            ),
            f"manual_add не зарегистрирован в состоянии {state}",
        )

    def test_manual_add_registered_in_main_menu(self):
        self.assert_manual_add_registered(MAIN_MENU)

    def test_manual_add_registered_in_settings(self):
        self.assert_manual_add_registered(SETTINGS)

    def test_manual_add_registered_in_temples(self):
        self.assert_manual_add_registered(TEMPLES)

    def test_manual_flow_states_and_day_handler_registered(self):
        for state in (MANUAL_DAY, MANUAL_TEXT, MANUAL_PREVIEW):
            with self.subTest(state=state):
                self.assertIn(state, self.states)

        self.assertTrue(
            any(
                isinstance(handler, CallbackQueryHandler)
                and handler.callback is manual_day
                for handler in self.states[MANUAL_DAY]
            )
        )


if __name__ == "__main__":
    unittest.main()
