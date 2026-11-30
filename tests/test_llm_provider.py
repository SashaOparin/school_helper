"""Выбор LLM-провайдера и его параметры без реальных API-вызовов."""

import importlib
import os
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


def completion_response(text="ok"):
    """Минимальный OpenAI-совместимый ответ с готовым content."""
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))]
    )


class LLMProviderTests(unittest.IsolatedAsyncioTestCase):
    """Каждый тест загружает настройки в чистом окружении и откатывает модули."""

    def setUp(self):
        self.settings = importlib.import_module("config.settings")
        self.llm = importlib.import_module("services.llm")

    @contextmanager
    def loaded_modules(self, env):
        """Перезагрузить настройки без значений из .env, затем восстановить их."""
        isolated_env = {
            name: ""
            for name in (
                "LLM_PROVIDER",
                "KIMI_API_KEY",
                "KIMI_BASE_URL",
                "OPENAI_API_KEY",
                "OPENAI_BASE_URL",
                "MODEL_TEXT",
                "MODEL_VISION",
            )
        }
        isolated_env.update(env)
        try:
            with (
                patch.dict(os.environ, isolated_env, clear=False),
                patch("dotenv.dotenv_values", return_value={}),
            ):
                settings = importlib.reload(self.settings)
                llm = importlib.reload(self.llm)
                yield settings, llm
        finally:
            importlib.reload(self.settings)
            importlib.reload(self.llm)

    async def test_default_provider_is_kimi(self):
        with self.loaded_modules({"KIMI_API_KEY": "test-kimi"}) as (settings, llm):
            client = llm.get_client()
            try:
                self.assertEqual(
                    str(client.base_url).rstrip("/"),
                    "https://api.kimi.ai/coding/v1",
                )
                self.assertEqual(settings.MODEL_TEXT, "kimi-for-coding")
                self.assertEqual(settings.MODEL_VISION, "kimi-for-coding")
            finally:
                await client.close()

    async def test_openai_provider_uses_openai_key_and_base(self):
        env = {"LLM_PROVIDER": "openai", "OPENAI_API_KEY": "test-openai"}
        with self.loaded_modules(env) as (settings, llm):
            client = llm.get_client()
            try:
                self.assertEqual(client.api_key, "test-openai")
                self.assertEqual(
                    str(client.base_url).rstrip("/"),
                    "https://api.openai.com/v1",
                )
                self.assertEqual(settings.MODEL_TEXT, "gpt-5-mini")
                self.assertEqual(settings.MODEL_VISION, "gpt-5-mini")
            finally:
                await client.close()

    async def test_openai_uses_max_completion_tokens(self):
        env = {"LLM_PROVIDER": "openai", "OPENAI_API_KEY": "test-openai"}
        with self.loaded_modules(env) as (_settings, llm):
            client = llm.get_client()
            create = AsyncMock(return_value=completion_response())
            try:
                with patch.object(client.chat.completions, "create", new=create):
                    self.assertEqual(await llm.ask("system", "user"), "ok")
                kwargs = create.await_args.kwargs
                self.assertIn("max_completion_tokens", kwargs)
                self.assertNotIn("max_tokens", kwargs)
                self.assertNotIn("reasoning_effort", kwargs)
            finally:
                await client.close()

    async def test_kimi_still_uses_max_tokens(self):
        env = {"LLM_PROVIDER": "kimi", "KIMI_API_KEY": "test-kimi"}
        with self.loaded_modules(env) as (_settings, llm):
            client = llm.get_client()
            create = AsyncMock(return_value=completion_response())
            try:
                with patch.object(client.chat.completions, "create", new=create):
                    self.assertEqual(await llm.ask("system", "user"), "ok")
                kwargs = create.await_args.kwargs
                self.assertIn("max_tokens", kwargs)
                self.assertNotIn("max_completion_tokens", kwargs)
                self.assertEqual(kwargs.get("reasoning_effort"), "low")
            finally:
                await client.close()

    async def test_openai_without_key_raises_llm_error(self):
        with self.loaded_modules({"LLM_PROVIDER": "openai"}) as (_settings, llm):
            with self.assertRaises(llm.LLMError) as caught:
                llm.get_client()
        self.assertIn("OPENAI_API_KEY", str(caught.exception))

    async def test_invalid_provider_falls_back_to_kimi(self):
        env = {"LLM_PROVIDER": "invalid", "KIMI_API_KEY": "test-kimi"}
        with self.assertLogs("config.settings", level="WARNING") as logs:
            with self.loaded_modules(env) as (settings, llm):
                self.assertEqual(settings.LLM_PROVIDER, "kimi")
                client = llm.get_client()
                try:
                    self.assertEqual(
                        str(client.base_url).rstrip("/"),
                        "https://api.kimi.ai/coding/v1",
                    )
                finally:
                    await client.close()
        self.assertTrue(any("LLM_PROVIDER" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
