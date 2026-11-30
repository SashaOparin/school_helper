"""Веб-поиск с подменяемым провайдером и загрузка HTML-страниц.

DuckDuckGo Lite — HTML-скрапинг без ключа и без квоты, может отдавать капчу;
поэтому провайдер подменяемый: приоритетно SearXNG, затем Brave, иначе DDG.
Загрузка только по HTTPS; HTTP-источники пропускаются, порт 80 на сервере не требуется.
"""

from __future__ import annotations

import hashlib
from collections import deque
from html.parser import HTMLParser
import json
import logging
import os
from pathlib import Path
import sqlite3
import time
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

import httpx

logger = logging.getLogger(__name__)

SEARCH_TIMEOUT = 20.0
FETCH_TIMEOUT = 25.0
CACHE_TTL_SECONDS = 7 * 24 * 60 * 60
SEARCH_RATE_LIMIT = 10
SEARCH_RATE_WINDOW = 60.0
MAX_REDIRECTS = 5
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


class _DuckDuckGoCaptchaError(Exception):
    """DuckDuckGo ответил проверкой человека вместо результатов."""


def _select_provider() -> str:
    """Выбрать провайдера по явно заданным переменным окружения."""
    if os.getenv("SEARX_URL", "").strip():
        return "searx"
    if os.getenv("BRAVE_API_KEY", "").strip():
        return "brave"
    return "ddg"


_search_times: deque[float] = deque()


def _allow_network_search() -> bool:
    """Разрешить не более десяти сетевых поисков в скользящем окне минуты."""
    now = time.monotonic()
    while _search_times and now - _search_times[0] >= SEARCH_RATE_WINDOW:
        _search_times.popleft()
    if len(_search_times) >= SEARCH_RATE_LIMIT:
        return False
    _search_times.append(now)
    return True


def _cache_connection() -> sqlite3.Connection:
    path = Path(os.getenv("WEB_CACHE_PATH", "web_cache.db"))
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=5)
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS web_cache (
            query_hash TEXT PRIMARY KEY,
            query TEXT,
            results_json TEXT,
            created_at REAL
        )
        """
    )
    return connection


def _query_hash(query: str) -> str:
    normalized = " ".join(query.split()).casefold()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _cache_get(query: str) -> list[dict] | None:
    connection: sqlite3.Connection | None = None
    try:
        connection = _cache_connection()
        row = connection.execute(
            "SELECT results_json, created_at FROM web_cache WHERE query_hash = ?",
            (_query_hash(query),),
        ).fetchone()
        if row is None:
            return None
        results_json, created_at = row
        if time.time() - float(created_at) >= CACHE_TTL_SECONDS:
            connection.execute(
                "DELETE FROM web_cache WHERE query_hash = ?", (_query_hash(query),)
            )
            connection.commit()
            return None
        results = json.loads(results_json)
        return results if isinstance(results, list) else None
    except (OSError, sqlite3.Error, ValueError, TypeError):
        logger.warning("Не удалось прочитать кэш веб-поиска", exc_info=True)
        return None
    finally:
        if connection is not None:
            connection.close()


def _cache_store(query: str, results: list[dict]) -> None:
    connection: sqlite3.Connection | None = None
    try:
        connection = _cache_connection()
        connection.execute(
            """
            INSERT INTO web_cache (query_hash, query, results_json, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(query_hash) DO UPDATE SET
                query = excluded.query,
                results_json = excluded.results_json,
                created_at = excluded.created_at
            """,
            (
                _query_hash(query),
                query,
                json.dumps(results, ensure_ascii=False),
                time.time(),
            ),
        )
        connection.commit()
    except (OSError, sqlite3.Error, TypeError):
        logger.warning("Не удалось записать кэш веб-поиска", exc_info=True)
    finally:
        if connection is not None:
            connection.close()


def _clean_results(items: list[Any], max_results: int) -> list[dict]:
    """Оставить корректные результаты, удалить рекламу и дубликаты URL."""
    cleaned: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        title = " ".join(str(item.get("title") or "").split())
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            continue
        if "duckduckgo.com" in parsed.netloc.lower() or url in seen:
            continue
        seen.add(url)
        result = {"title": title or url, "url": url}
        if parsed.scheme != "https":
            result["https"] = False
        cleaned.append(result)
        if len(cleaned) >= max_results:
            break
    return cleaned


class _DDGLiteParser(HTMLParser):
    """Извлечь из DuckDuckGo Lite ссылки с классом result-link."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[dict] = []
        self._href: str | None = None
        self._title: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        if "result-link" in classes:
            self._href = attributes.get("href")
            self._title = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._title.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() != "a" or self._href is None:
            return
        href = urljoin("https://duckduckgo.com", self._href)
        parsed = urlparse(href)
        if "duckduckgo.com" in parsed.netloc.lower():
            redirect_query = parse_qs(parsed.query)
            target = redirect_query.get("uddg", [""])[0]
            if target:
                href = target
        self.items.append({"title": " ".join(self._title), "url": href})
        self._href = None
        self._title = []


async def _search_searx(query: str, max_results: int) -> list[dict]:
    base_url = os.environ["SEARX_URL"].strip().rstrip("/")
    async with httpx.AsyncClient(
        timeout=SEARCH_TIMEOUT,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    ) as client:
        response = await client.get(
            f"{base_url}/search", params={"q": query, "format": "json"}
        )
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, dict):
        return []
    return _clean_results(payload.get("results") or [], max_results)


async def _search_brave(query: str, max_results: int) -> list[dict]:
    api_key = os.environ["BRAVE_API_KEY"].strip()
    async with httpx.AsyncClient(
        timeout=SEARCH_TIMEOUT,
        follow_redirects=True,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "X-Subscription-Token": api_key,
        },
    ) as client:
        response = await client.get(
            "https://api.search.brave.com/res/v1/web/search",
            params={"q": query, "count": max_results},
        )
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("web"), dict):
        return []
    return _clean_results(payload["web"].get("results") or [], max_results)


async def _search_ddg(query: str, max_results: int) -> list[dict]:
    async with httpx.AsyncClient(
        timeout=SEARCH_TIMEOUT,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    ) as client:
        response = await client.post(
            "https://lite.duckduckgo.com/lite/", data={"q": query}
        )
        response.raise_for_status()
        if response.status_code == 202 or "anomaly-modal" in response.text:
            raise _DuckDuckGoCaptchaError
    parser = _DDGLiteParser()
    parser.feed(response.text)
    return _clean_results(parser.items, max_results)


async def search(query: str, max_results: int = 5) -> list[dict]:
    """Найти страницы; сначала проверить семидневный SQLite-кэш.

    При сетевой ошибке возвращается пустой список, исключение не пробрасывается.
    """
    if not query.strip() or max_results <= 0:
        return []
    cached = _cache_get(query)
    if cached is not None:
        return _clean_results(cached, max_results)
    if not _allow_network_search():
        logger.warning("Превышен лимит веб-поиска: 10 запросов за 60 секунд")
        return []
    try:
        provider = _select_provider()
        if provider == "searx":
            results = await _search_searx(query, max_results)
        elif provider == "brave":
            results = await _search_brave(query, max_results)
        else:
            results = await _search_ddg(query, max_results)
    except Exception as exc:  # noqa: BLE001 — сеть и разбор не должны ронять бота
        logger.warning("Ошибка веб-поиска: %s", type(exc).__name__)
        return []
    _cache_store(query, results)
    return results


class _HTMLTextParser(HTMLParser):
    """Собрать текст HTML без содержимого script и style."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style"}:
            self._ignored_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style"} and self._ignored_depth:
            self._ignored_depth -= 1

    def handle_data(self, data: str) -> None:
        if not self._ignored_depth:
            self.parts.append(data)

    def text(self) -> str:
        return " ".join(" ".join(self.parts).split())


def _is_https_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        return (
            parsed.scheme.lower() == "https"
            and bool(parsed.hostname)
            and parsed.port != 80
        )
    except ValueError:
        return False


async def fetch_text(url: str, max_chars: int = 12000) -> str:
    """Загрузить HTML только по HTTPS и вернуть очищенный текст с лимитом.

    HTTP отклоняется до запроса. Редиректы выполняются вручную, чтобы ни один
    промежуточный или финальный URL не привёл к обращению по HTTP/порту 80.
    При сетевой ошибке, не-HTML ответе или небезопасном URL возвращается ``""``.
    """
    if max_chars <= 0 or not _is_https_url(url):
        return ""

    current_url = url
    try:
        async with httpx.AsyncClient(
            timeout=FETCH_TIMEOUT,
            follow_redirects=False,
            headers={"User-Agent": USER_AGENT},
        ) as client:
            for redirect_number in range(MAX_REDIRECTS + 1):
                response = await client.get(current_url)
                location = response.headers.get("location")
                if response.status_code not in {301, 302, 303, 307, 308} or not location:
                    break
                if redirect_number >= MAX_REDIRECTS:
                    return ""
                next_url = urljoin(str(response.url), location)
                if not _is_https_url(next_url):
                    return ""
                current_url = next_url

            if not _is_https_url(str(response.url)):
                return ""
            response.raise_for_status()
            content_type = response.headers.get("content-type", "")
            if content_type.partition(";")[0].strip().lower() != "text/html":
                return ""
            html = response.text
    except Exception as exc:  # noqa: BLE001 — недоступная страница не роняет диалог
        logger.warning("Ошибка загрузки страницы: %s", type(exc).__name__)
        return ""

    parser = _HTMLTextParser()
    parser.feed(html)
    parser.close()
    return parser.text()[:max_chars]
