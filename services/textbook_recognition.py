"""Распознавание обложки учебника и его оглавления по фотографии."""

from __future__ import annotations

import json
import math
from typing import Any

_COVER_SYSTEM_PROMPT = """Ты распознаёшь фотографию обложки учебника.
Верни СТРОГО один JSON-объект без Markdown, пояснений и другого текста:
{"subject":"строка","author":"строка","title":"строка","publisher":"строка","year":целое_число_или_null,"confidence":число_от_0_до_1}
Не выдумывай отсутствующие сведения: для неизвестного года используй null,
а неуверенность отражай в confidence."""

_TOC_SYSTEM_PROMPT = """Ты распознаёшь фотографию оглавления учебника.
Верни СТРОГО один JSON-объект без Markdown, пояснений и другого текста:
{"topics":[{"title":"название темы"}]}
Сохрани порядок тем в оглавлении. Допустимо от 1 до 100 тем; название каждой
темы — от 1 до 200 символов. Не добавляй нумерацию, страницы и комментарии
в отдельные поля."""


def _json_object(raw: str) -> dict[str, Any]:
    if not isinstance(raw, str):
        raise ValueError("Ответ модели должен быть JSON-строкой.")
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError("Модель вернула невалидный JSON.") from exc
    if not isinstance(payload, dict):
        raise ValueError("Корнем ответа модели должен быть JSON-объект.")
    return payload


async def recognize_textbook(image_data_url: str, class_num: int) -> dict:
    """Извлечь метаданные обложки и строго проверить ответ модели."""
    from services.llm import ask_image

    raw = await ask_image(
        system=_COVER_SYSTEM_PROMPT,
        text=(
            f"Ученик учится в {class_num} классе. "
            "Распознай метаданные учебника на этой обложке."
        ),
        image_data_url=image_data_url,
    )
    payload = _json_object(raw)
    required_keys = {"subject", "author", "title", "publisher", "year", "confidence"}
    if set(payload) != required_keys:
        raise ValueError("В метаданных учебника отсутствуют поля или есть лишние поля.")

    for key in ("subject", "author", "title", "publisher"):
        if not isinstance(payload[key], str):
            raise ValueError(f"Поле {key} должно быть строкой.")

    year = payload["year"]
    if year is not None and (not isinstance(year, int) or isinstance(year, bool)):
        raise ValueError("Поле year должно быть целым числом или null.")

    confidence = payload["confidence"]
    if (
        not isinstance(confidence, (int, float))
        or isinstance(confidence, bool)
        or not math.isfinite(confidence)
        or not 0 <= confidence <= 1
    ):
        raise ValueError("Поле confidence должно быть числом от 0 до 1.")

    return {key: payload[key] for key in required_keys}


async def recognize_toc(image_data_url: str) -> list[dict]:
    """Извлечь темы оглавления в исходном порядке и провалидировать их."""
    from services.llm import ask_image

    raw = await ask_image(
        system=_TOC_SYSTEM_PROMPT,
        text="Распознай темы на этой фотографии оглавления.",
        image_data_url=image_data_url,
    )
    payload = _json_object(raw)
    if set(payload) != {"topics"} or not isinstance(payload["topics"], list):
        raise ValueError("Ожидался JSON-объект только со списком topics.")

    topics = payload["topics"]
    if not 1 <= len(topics) <= 100:
        raise ValueError("Количество тем должно быть от 1 до 100.")

    result: list[dict] = []
    for topic in topics:
        if not isinstance(topic, dict) or set(topic) != {"title"}:
            raise ValueError("Каждая тема должна быть объектом только с полем title.")
        title = topic["title"]
        if (
            not isinstance(title, str)
            or not title.strip()
            or not 1 <= len(title) <= 200
        ):
            raise ValueError("Название темы должно содержать от 1 до 200 символов.")
        result.append({"title": title})
    return result
