"""Проверка существования учебника в интернете через общий web-слой."""

from __future__ import annotations

import json
from typing import Any

_LOOKUP_SYSTEM_PROMPT = """Ты проверяешь, найден ли конкретный школьный учебник
в представленных результатах интернет-поиска. Не используй выдуманные источники
и не считай похожее название достаточным подтверждением. Верни СТРОГО один
JSON-объект без Markdown и пояснений вне JSON:
{"found":true_или_false,"source_url":"подтверждающая ссылка или пустая строка","note":"краткое обоснование"}.
Если учебник не подтверждён, верни found=false и source_url=""."""


def _search_query(meta: dict) -> str:
    author = str(meta.get("author") or "").strip()
    title = str(meta.get("title") or "").strip()
    class_value = meta.get("class_num", meta.get("class", ""))
    class_text = str(class_value or "").strip()
    if class_text and not class_text.endswith("класс"):
        class_text = f"{class_text} класс"
    return " ".join(
        part for part in (author, title, class_text, "оглавление") if part
    )


def _search_text(results: Any) -> str:
    if isinstance(results, str):
        return results
    return json.dumps(results, ensure_ascii=False, default=str)


def _lookup_payload(raw: str) -> dict:
    if not isinstance(raw, str):
        raise ValueError("Ответ модели должен быть JSON-строкой.")
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError("Модель вернула невалидный JSON проверки учебника.") from exc

    required_keys = {"found", "source_url", "note"}
    if not isinstance(payload, dict) or set(payload) != required_keys:
        raise ValueError("Ожидались только поля found, source_url и note.")
    if not isinstance(payload["found"], bool):
        raise ValueError("Поле found должно быть булевым.")
    if not isinstance(payload["source_url"], str):
        raise ValueError("Поле source_url должно быть строкой.")
    if not isinstance(payload["note"], str):
        raise ValueError("Поле note должно быть строкой.")
    return {
        "found": payload["found"],
        "source_url": payload["source_url"],
        "note": payload["note"],
    }


async def lookup_textbook(meta: dict) -> dict:
    """Найти подтверждение учебника и вернуть found/source_url/note."""
    try:
        from services.web import search
    except ImportError as exc:
        raise ImportError(
            "Для lookup_textbook нужен services.web.search; "
            "интернет-слой пока недоступен."
        ) from exc

    from services.llm import ask

    query = _search_query(meta)
    results = await search(query)
    raw = await ask(
        system=_LOOKUP_SYSTEM_PROMPT,
        user=(
            f"Учебник: {json.dumps(meta, ensure_ascii=False, default=str)}\n"
            f"Поисковый запрос: {query}\n"
            f"Результаты поиска: {_search_text(results)}\n"
            "Определи, найден ли этот учебник в интернете и какая ссылка "
            "подтверждает это. Опирайся только на приведённые результаты поиска."
        ),
    )
    return _lookup_payload(raw)
