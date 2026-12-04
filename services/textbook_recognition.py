"""Распознавание обложки учебника и его оглавления по фотографии."""

from __future__ import annotations

import asyncio
from base64 import b64encode
import json
import math
from pathlib import Path
import re
import time
from typing import Any

import pymupdf

from services import book_to_md

_COVER_SYSTEM_PROMPT = """Ты распознаёшь лицевую и оборотную стороны обложки одного учебника.
Верни СТРОГО один JSON-объект без Markdown, пояснений и другого текста:
{"subject":"строка","author":"строка","title":"строка","publisher":"строка","year":целое_число_или_null,"isbn":"строка или пустая строка","confidence":число_от_0_до_1}
Не выдумывай отсутствующие сведения: для неизвестного года используй null,
пустую строку для неизвестного ISBN, а неуверенность отражай в confidence."""

_TOC_SYSTEM_PROMPT = """Ты распознаёшь фотографию оглавления учебника.
Верни СТРОГО один JSON-объект без Markdown, пояснений и другого текста:
{"topics":[{"title":"название темы"}]}
Сохрани порядок тем в оглавлении. Допустимо от 1 до 100 тем; название каждой
темы — от 1 до 200 символов. Сохрани обозначение главы или параграфа, если
оно есть в заголовке, но убери номера страниц и точки до них."""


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


async def recognize_textbook(
    image_data_url: str, class_num: int | None, *, back_image: str | None = None
) -> dict:
    """Извлечь метаданные обложки и строго проверить ответ модели."""
    from services.llm import ask_image

    raw = await ask_image(
        system=_COVER_SYSTEM_PROMPT,
        text=(
            (f"Ученик учится в {class_num} классе. " if class_num else "")
            + "Определи сведения об издании по обложке."
        ),
        image_data_url=image_data_url,
        extra_images=(back_image,) if back_image else (),
    )
    payload = _json_object(raw)
    required_keys = {"subject", "author", "title", "publisher", "year", "confidence"}
    if not required_keys <= set(payload) <= required_keys | {"isbn"}:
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

    isbn = payload.get("isbn", "")
    if not isinstance(isbn, str):
        raise ValueError("Поле isbn должно быть строкой.")
    isbn = re.sub(r"[^0-9X]", "", isbn.upper())
    return {
        **{key: payload[key] for key in required_keys},
        "isbn": isbn if len(isbn) in {10, 13} else "",
    }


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


def bookmark_titles(document: pymupdf.Document) -> list[str]:
    return [
        title
        for _, title, page in document.get_toc(simple=True)
        if title.strip() and 1 <= page <= document.page_count
    ]


def _pdf_toc(path: Path) -> tuple[list[str], list[str]]:
    """Получить закладки или изображения страниц печатного оглавления."""
    with pymupdf.open(path) as document:
        if bookmarks := bookmark_titles(document):
            return bookmarks, []

        images = []
        current_toc = False
        for page in document:
            text = page.get_text()
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            heading = any(
                line.casefold().rstrip(".:") in {"оглавление", "содержание"}
                for line in lines[:5]
            )
            if heading or (current_toc and book_to_md.is_toc_text(text, limit=4000)):
                scale = min(1.5, 1750 / max(page.rect.width, page.rect.height, 1))
                pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
                image = b64encode(pixmap.tobytes("jpeg")).decode("ascii")
                images.append(f"data:image/jpeg;base64,{image}")
                current_toc = True
                if len(images) == 5:
                    break
            else:
                current_toc = False
        return [], images


async def read_pdf_toc(path: Path) -> list[str]:
    """Распознать оглавление PDF, когда оно присутствует."""
    bookmarks, images = await asyncio.to_thread(_pdf_toc, path)
    if bookmarks:
        return list(dict.fromkeys(" ".join(title.split()) for title in bookmarks))

    from services.llm import LLMError

    titles = []
    deadline = time.monotonic() + 35
    for image in images:
        try:
            async with asyncio.timeout(max(0, deadline - time.monotonic())):
                topics = await recognize_toc(image)
        except (LLMError, TimeoutError, ValueError):
            return []
        titles.extend(topic["title"] for topic in topics)
    return list(dict.fromkeys(titles))
