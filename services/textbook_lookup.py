"""Проверка существования учебника в интернете через общий web-слой."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any
from urllib.parse import urldefrag, urljoin, urlsplit

import httpx
import pymupdf

from services import book_to_md, llm, web
from services.file_guard import MAX_PDF_BYTES, validate_pdf_bytes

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


# Издатели и публичный каталог НЭБ. Прочие результаты поиска не скачиваем.
logger = logging.getLogger(__name__)

_PDF_HOSTS = ("prosv.ru", "rosuchebnik.ru", "rusneb.ru")
_PDF_CONTENT_TYPES = {"application/pdf", "application/octet-stream"}


def _official_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        return (
            parts.scheme == "https"
            and parts.username is None
            and parts.password is None
            and parts.port in (None, 443)
            and any(host == root or host.endswith("." + root) for root in _PDF_HOSTS)
        )
    except ValueError:
        return False


async def _download_pdf(client: httpx.AsyncClient, url: str) -> tuple[bytes, str] | None:
    for _ in range(4):
        if not _official_url(url):
            return None
        async with client.stream("GET", url) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers.get("location", ""))
                continue
            response.raise_for_status()
            content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type not in _PDF_CONTENT_TYPES:
                return None
            size = response.headers.get("content-length", "")
            if size.isdecimal() and int(size) > MAX_PDF_BYTES:
                return None
            data = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                if len(data) + len(chunk) > MAX_PDF_BYTES:
                    return None
                data.extend(chunk)
            if data.startswith(b"%PDF-"):
                return bytes(data), str(response.url)
            return None
    return None


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.casefold().replace("ё", "е"))


def _matches_edition(data: bytes, meta: dict, titles: list[str]) -> bool:
    if not validate_pdf_bytes(data).get("ok"):
        return False
    with pymupdf.open(stream=data, filetype="pdf") as document:
        if document.page_count < 9:
            return False
        front = "\n".join(document[index].get_text() for index in range(min(7, document.page_count)))
        front_words = set(_words(front))
        title_words = set(_words(str(meta.get("title") or "")))
        author_words = {word for word in _words(str(meta.get("author") or "")) if len(word) > 2}
        if not title_words or not author_words or not (title_words | author_words) <= front_words:
            return False
        isbn = meta.get("isbn")
        if isbn:
            edition = re.sub(r"[\s\-‐–—]", "", front.upper())
            if isbn not in edition:
                return False
        elif str(meta.get("year") or "") not in front_words:
            return False

        # В открытом предпросмотре могут совпасть обложка и оглавление.
        # Проверяем наличие последних глав в основном тексте.
        trailing_titles = [
            " ".join(word for word in _words(title) if not word.isdecimal())
            for title in titles[-3:]
        ]
        for page in document.pages(start=max(7, document.page_count // 2)):
            page_text = page.get_text()
            if book_to_md.is_toc_text(page_text, limit=1000):
                continue
            normalized = " ".join(_words(page_text))
            if any(len(title) >= 8 and title in normalized for title in trailing_titles):
                return True
    return False


async def _search_pdf_urls(query: str) -> list[str]:
    if os.getenv("SEARX_URL") or os.getenv("BRAVE_API_KEY") or llm.LLM_PROVIDER == "kimi":
        domains = " OR ".join(f"site:{host}" for host in _PDF_HOSTS)
        results = await web.search(f"{query} filetype:pdf ({domains})", max_results=12)
        urls = [result["url"] for result in results if _official_url(result["url"])]
        if urls:
            return urls
    try:
        return await llm.search_source_urls(query, _PDF_HOSTS)
    except llm.LLMError as error:
        logger.warning("Поиск PDF недоступен: %s", error)
        return []


async def find_official_pdf(meta: dict, titles: list[str]) -> tuple[bytes, str] | None:
    """Найти открытый PDF этого издания, исключив неподтверждённые копии."""
    if not meta.get("title") or not meta.get("author") or not (meta.get("isbn") or meta.get("year")):
        return None

    text = " ".join(
        str(meta[key])
        for key in ("author", "title", "class_num", "publisher", "year")
        if meta.get(key)
    )
    async with httpx.AsyncClient(
        timeout=8,
        follow_redirects=False,
        headers={"User-Agent": web.USER_AGENT, "Accept-Encoding": "identity"},
    ) as client:
        try:
            async with asyncio.timeout(55):
                results = await _search_pdf_urls(text[:300])
                urls = sorted(
                    dict.fromkeys(urldefrag(url).url for url in results if _official_url(url)),
                    key=lambda url: not urlsplit(url).path.lower().endswith(".pdf"),
                )
                for url in urls[:5]:
                    try:
                        candidate = await _download_pdf(client, url)
                        if candidate and await asyncio.to_thread(
                            _matches_edition, candidate[0], meta, titles
                        ):
                            return candidate
                    except (httpx.HTTPError, OSError, RuntimeError, ValueError):
                        continue
        except TimeoutError:
            return None
    return None
