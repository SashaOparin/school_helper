"""Единственная точка обращения бота к модели.

Провайдер выбирается через ``LLM_PROVIDER``: Kimi, OpenAI и OpenRouter используют
OpenAI-совместимый ``chat/completions``. Клиент создаётся только здесь;
обработчики вызывают :func:`ask` и :func:`ask_image`.

Особенности Kimi, учтённые в слое:

* модель тратит заметную часть ответа на reasoning, поэтому ``max_tokens``
  меньше 800 почти всегда даёт пустой ``content`` — значение поднимается
  до :data:`MIN_MAX_TOKENS`;
* reasoning приходит отдельным полем ``message.reasoning_content`` и никогда
  не попадает в возвращаемый текст;
* картинка передаётся частью ``{"type": "image_url", "image_url": {"url": ...}}``
  с ``data:image/...;base64,...``;
* ``web_search`` и распознавания аудио у провайдера нет.
"""

from __future__ import annotations

import logging
import json
from typing import Any

from openai import AsyncOpenAI

from config.settings import (
    KIMI_BASE_URL,
    LLM_PROVIDER,
    MODEL_TEXT,
    MODEL_VISION,
    OPENAI_BASE_URL,
    OPENROUTER_BASE_URL,
    require_kimi_key,
    require_openai_key,
    require_openrouter_key,
)
from services import web

logger = logging.getLogger(__name__)

# Меньше 800 токенов модель расходует на reasoning и возвращает пустой content.
MIN_MAX_TOKENS: int = 800
DEFAULT_MAX_TOKENS: int = 900
DEFAULT_IMAGE_MAX_TOKENS: int = 1500

TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Найти в интернете актуальные страницы по текстовому запросу.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Короткий поисковый запрос с предметом, темой и классом.",
                    }
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_page",
            "description": "Загрузить и очистить текст HTML-страницы по HTTPS-адресу.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Полный HTTPS-URL страницы из результатов web_search.",
                    }
                },
                "required": ["url"],
                "additionalProperties": False,
            },
        },
    },
]


class LLMError(Exception):
    """Ошибка обращения к модели: нет ключа, сеть, API или разбор ответа.

    В тексте ошибки нет ключа и тела запроса — только тип исходного
    исключения, поэтому сообщение можно писать в лог и показывать ученику.
    """


_client: AsyncOpenAI | None = None
_client_cache_key: tuple[str, str, str] | None = None


def _api_error(exc: BaseException) -> LLMError:
    """Обернуть исключение провайдера, не раскрывая ключ и тело запроса."""
    provider_name = {"kimi": "Kimi", "openai": "OpenAI", "openrouter": "OpenRouter"}[LLM_PROVIDER]
    status = getattr(exc, "status_code", None)
    suffix = f" (HTTP {status})" if status else ""
    return LLMError(f"Ошибка обращения к {provider_name} API: {type(exc).__name__}{suffix}")


def get_client() -> AsyncOpenAI:
    """Вернуть клиент выбранного провайдера, создав его при первом вызове.

    Ключ читается в момент вызова: при импорте модуля его может ещё не быть.
    Смена провайдера, адреса или ключа создаёт новый клиент вместо старого кэша.
    """
    global _client, _client_cache_key

    if LLM_PROVIDER == "openrouter":
        key_name = "OPENROUTER_API_KEY"
        require_key = require_openrouter_key
        base_url = OPENROUTER_BASE_URL
    elif LLM_PROVIDER == "openai":
        key_name = "OPENAI_API_KEY"
        require_key = require_openai_key
        base_url = OPENAI_BASE_URL
    else:
        key_name = "KIMI_API_KEY"
        require_key = require_kimi_key
        base_url = KIMI_BASE_URL

    try:
        api_key = require_key()
    except RuntimeError:
        raise LLMError(
            f"Не задана обязательная переменная окружения {key_name}."
        ) from None

    cache_key = (LLM_PROVIDER, base_url, api_key)
    if _client is None or _client_cache_key != cache_key:
        _client = AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
            timeout=90,
            max_retries=1,
        )
        _client_cache_key = cache_key
    return _client


def _response_text(response: Any) -> str:
    """Достать content первого ответа, отбросив reasoning_content."""
    try:
        message = response.choices[0].message
    except Exception as exc:  # noqa: BLE001 — структура ответа непредсказуема
        raise _api_error(exc) from None

    content = getattr(message, "content", None)
    if not isinstance(content, str):
        return ""
    return content.strip()


def _effective_max_tokens(max_tokens: int) -> int:
    """Не дать вызвать модель с лимитом, при котором content пустой."""
    return max(int(max_tokens), MIN_MAX_TOKENS)


def _token_limit_kwargs(max_tokens: int) -> dict[str, int]:
    """Передать лимит в параметре, поддерживаемом выбранным провайдером."""
    if LLM_PROVIDER == "openai":
        return {"max_completion_tokens": max_tokens}
    return {"max_tokens": max_tokens}


async def ask(
    system: str,
    user: str,
    *,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    reasoning_effort: str | None = "low",
) -> str:
    """Текстовый запрос к модели; возвращает только ответ, без reasoning.

    ``temperature`` не передаётся: Kimi принимает только 1.0 и отвечает
    ``invalid temperature`` на любое другое значение.

    ``reasoning_effort="low"`` передаётся только Kimi — экономия: на замере
    29.11.2026 ответ той же длины стоил 117 токенов вместо 228 (размышления 17
    вместо 127). Для сложных задач можно передать ``None`` — тогда параметр не
    отправляется.

    Если модель всё равно потратила лимит на reasoning и вернула пустой content,
    запрос повторяется с удвоенным лимитом (не больше двух попыток).
    """
    client = get_client()
    attempt_limit = _effective_max_tokens(max_tokens)
    extra = {}
    if reasoning_effort and LLM_PROVIDER == "kimi":
        extra["reasoning_effort"] = reasoning_effort
    for attempt in range(2):
        try:
            response = await client.chat.completions.create(
                model=MODEL_TEXT,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                **_token_limit_kwargs(attempt_limit),
                **extra,
            )
        except Exception as exc:  # noqa: BLE001 — сеть, API, таймаут, лимиты
            raise _api_error(exc) from None

        text = _response_text(response)
        if text or attempt == 1 or attempt_limit >= 4000:
            return text
        logger.warning(
            "Пустой ответ модели при max_tokens=%d — повтор с увеличенным лимитом",
            attempt_limit,
        )
        attempt_limit = min(attempt_limit * 2, 4000)

    return ""


async def ask_image(
    system: str,
    text: str,
    image_data_url: str,
    *,
    max_tokens: int = DEFAULT_IMAGE_MAX_TOKENS,
    extra_images: tuple[str, ...] = (),
    timeout: float | None = None,
) -> str:
    """Запрос с картинкой (data URL); возвращает только ответ, без reasoning."""
    if not image_data_url.strip():
        raise LLMError("Пустая ссылка на изображение.")

    client = get_client()
    request = {
        "model": MODEL_VISION,
        "messages": [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": text},
                    *(
                        {"type": "image_url", "image_url": {"url": image}}
                        for image in (image_data_url, *extra_images)
                    ),
                ],
            },
        ],
        **_token_limit_kwargs(_effective_max_tokens(max_tokens)),
    }
    if timeout is not None:
        request["timeout"] = timeout
    if LLM_PROVIDER == "kimi":
        # Разбор оглавления не требует рассуждений: reasoning стоит токенов.
        request["reasoning_effort"] = "low"
    try:
        try:
            response = await client.chat.completions.create(**request)
        except Exception as exc:  # noqa: BLE001 — провайдер мог не знать параметр
            if "reasoning_effort" not in str(exc):
                raise
            request.pop("reasoning_effort", None)
            response = await client.chat.completions.create(**request)
    except Exception as exc:  # noqa: BLE001 — сеть, API, таймаут, лимиты
        raise _api_error(exc) from None

    return _response_text(response)


async def search_source_urls(query: str, domains: tuple[str, ...]) -> list[str]:
    """Поиск средствами провайдера ИИ. Используем адреса из источников ответа."""
    if LLM_PROVIDER not in {"openai", "openrouter"}:
        return []

    client = get_client()
    prompt = (
        "Найди прямые общедоступные ссылки на полный PDF указанного издания. "
        "Используй веб-поиск и укажи источники. Запрос: " + query
    )
    try:
        if LLM_PROVIDER == "openai":
            response = await client.responses.create(
                model=MODEL_TEXT,
                input=prompt,
                tools=[{
                    "type": "web_search",
                    "filters": {"allowed_domains": list(domains)},
                    "search_context_size": "low",
                }],
                include=["web_search_call.action.sources"],
                max_tool_calls=2,
                max_output_tokens=900,
                store=False,
            )
            urls = []
            for item in response.output:
                if item.type == "web_search_call":
                    urls.extend(
                        source.url
                        for source in (getattr(item.action, "sources", None) or [])
                        if source.type == "url"
                    )
                    if page_url := getattr(item.action, "url", None):
                        urls.append(page_url)
                elif item.type == "message":
                    urls.extend(
                        annotation.url
                        for part in item.content
                        for annotation in (getattr(part, "annotations", None) or [])
                        if annotation.type == "url_citation"
                    )
            return list(dict.fromkeys(urls))

        response = await client.chat.completions.create(
            model=MODEL_TEXT,
            messages=[{"role": "user", "content": prompt}],
            **_token_limit_kwargs(_effective_max_tokens(900)),
            extra_body={
                "tools": [{
                    "type": "openrouter:web_search",
                    "parameters": {
                        "allowed_domains": list(domains),
                        "max_uses": 2,
                        "max_results": 6,
                        "search_context_size": "low",
                    },
                }],
                "max_tool_calls": 2,
            },
        )
        return [
            annotation.url_citation.url
            for annotation in (response.choices[0].message.annotations or [])
            if annotation.type == "url_citation"
        ]
    except Exception as exc:  # noqa: BLE001 — ключ и содержимое ответа не попадут в лог
        raise _api_error(exc) from None

def _assistant_tool_message(message: Any, tool_calls: list[Any]) -> dict[str, Any]:
    """Сохранить вызовы инструментов в OpenAI-совместимом сообщении."""
    calls: list[dict[str, Any]] = []
    for call in tool_calls:
        function = getattr(call, "function", None)
        arguments = getattr(function, "arguments", "{}")
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments, ensure_ascii=False)
        calls.append(
            {
                "id": str(getattr(call, "id", "")),
                "type": getattr(call, "type", "function"),
                "function": {
                    "name": str(getattr(function, "name", "")),
                    "arguments": arguments,
                },
            }
        )
    content = getattr(message, "content", None)
    assistant_message = {
        "role": "assistant",
        "content": content if isinstance(content, str) else None,
        "tool_calls": calls,
    }
    if LLM_PROVIDER == "openrouter":
        reasoning_details = getattr(message, "reasoning_details", None)
        if reasoning_details:
            assistant_message["reasoning_details"] = reasoning_details
    return assistant_message


async def _run_tool(name: str, arguments: str) -> str:
    """Выполнить разрешённый инструмент и вернуть строку для role=tool."""
    try:
        payload = json.loads(arguments or "{}")
        if not isinstance(payload, dict):
            return "Ошибка аргументов инструмента: ожидался JSON-объект."
        if name == "web_search":
            query = payload.get("query")
            if not isinstance(query, str) or not query.strip():
                return "Ошибка web_search: нужен непустой query."
            results = await web.search(query)
            return json.dumps(results, ensure_ascii=False)
        if name == "fetch_page":
            url = payload.get("url")
            if not isinstance(url, str) or not url.strip():
                return "Ошибка fetch_page: нужен непустой url."
            return await web.fetch_text(url)
        return f"Неизвестный инструмент: {name}."
    except Exception as exc:  # noqa: BLE001 — ошибка возвращается модели как результат
        logger.warning("Ошибка инструмента %s: %s", name, type(exc).__name__)
        return f"Ошибка выполнения инструмента: {type(exc).__name__}."


async def ask_with_tools(
    system: str,
    user: str,
    *,
    max_steps: int = 4,
    max_tokens: int = 2000,
) -> str:
    """Дать модели веб-инструменты; вернуть финальный content без reasoning."""
    client = get_client()
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    last_content = ""
    steps = 0

    for steps in range(1, max_steps + 1):
        try:
            response = await client.chat.completions.create(
                model=MODEL_TEXT,
                messages=messages,
                **_token_limit_kwargs(_effective_max_tokens(max_tokens)),
                tools=TOOLS_SCHEMA,
            )
            message = response.choices[0].message
        except Exception as exc:  # noqa: BLE001 — сеть, API, разбор ответа
            raise _api_error(exc) from None

        content = getattr(message, "content", None)
        if isinstance(content, str) and content.strip():
            last_content = content.strip()
        tool_calls = getattr(message, "tool_calls", None) or []
        if not tool_calls:
            return _response_text(response)

        messages.append(_assistant_tool_message(message, tool_calls))
        for call in tool_calls:
            function = getattr(call, "function", None)
            name = str(getattr(function, "name", ""))
            arguments = getattr(function, "arguments", "{}")
            if not isinstance(arguments, str):
                arguments = json.dumps(arguments, ensure_ascii=False)
            result = await _run_tool(name, arguments)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": str(getattr(call, "id", "")),
                    "content": result,
                }
            )

    logger.warning("Модель не дала финальный ответ за %d шагов", steps)
    return last_content

