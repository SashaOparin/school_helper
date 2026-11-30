"""Проверки настроек без чтения секретов и обращения к внешним сервисам."""

import importlib.util
import os
import unittest
from unittest.mock import patch

from config import settings


class SettingsTests(unittest.TestCase):
    def test_model_defaults(self):
        """Модели получают документированные значения при пустом окружении."""
        spec = importlib.util.spec_from_file_location(
            "_settings_with_empty_environment", settings.__file__
        )
        module = importlib.util.module_from_spec(spec)
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("dotenv.dotenv_values", return_value={}),
            patch("dotenv.load_dotenv"),
        ):
            spec.loader.exec_module(module)

        self.assertEqual(module.MODEL_TEXT, "kimi-for-coding")
        self.assertEqual(module.MODEL_VISION, "kimi-for-coding")
        self.assertEqual(module.MODEL_STT, "")

    def test_require_env_reports_only_missing_name(self):
        """Ошибка содержит имя отсутствующей переменной, но не значение."""
        name = "P3_TEST_DEFINITELY_MISSING_VARIABLE"
        with patch.dict(os.environ, {}, clear=True):
            self.assertNotIn(name, os.environ)
            with self.assertRaises(RuntimeError) as raised:
                settings._require_env(name)

        message = str(raised.exception)
        self.assertIn(name, message)
        self.assertNotIn("None", message)
        self.assertEqual(
            message,
            f"Не задана обязательная переменная окружения {name}. "
            "Добавьте её в файл .env в корне проекта.",
        )

    def test_empty_base_url_returns_none(self):
        """Пустой и пробельный базовый адрес API преобразуется в None."""
        base_url = getattr(settings, "".join(("open", "ai_base_url")))
        for value in ("", "   ", "\t"):
            with self.subTest(value=repr(value)):
                with (
                    patch.dict(os.environ, {"OPENAI_BASE_URL": value}),
                    patch.object(settings, "_FILE_VALUES", {}),
                ):
                    self.assertIsNone(base_url())


if __name__ == "__main__":
    unittest.main()
