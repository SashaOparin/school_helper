"""Фрагмент последнего учебника ученика для предметных режимов."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from pathlib import Path
import re
import sqlite3
import sys

import aiosqlite
import pymupdf

from db import textbook_crud
from services import book_store, book_to_md, llm

logger = logging.getLogger(__name__)

DEFAULT_MAX_CHARS = 20000
SUMMARY_CHUNK_CHARS = 12000
SUMMARY_OVERLAP_CHARS = 300
SUMMARY_PREFIX = "[конспект по частям]"

#: Строка-маркер страницы в MD учебника: «## Страница 46».
_PAGE_MARKER_RE = re.compile(r"^##\s*Страница\s+\d+\s*$")
#: Заголовок, начинающийся с номера параграфа: «§11 СТРОЕНИЕ ВЕЩЕСТВА».
_SECTION_HEAD_RE = re.compile(r"^\s*[§\x00]\s*(\d{1,3})\b")
#: Номер параграфа в конце заголовка: «И ИХ ПРИМЕНЕНИЕ §13».
_SECTION_TAIL_RE = re.compile(r"[§\x00]\s*(\d{1,3})\s*$")
#: Голый номер страницы в колонтитуле: «47».
_PAGE_NUMBER_RE = re.compile(r"^\s*\d{1,4}\s*$")
#: Колонтитул главы: «ГЛАВА 2. Строение вещества».
_CHAPTER_HEADER_RE = re.compile(r"^\s*ГЛАВА\s+\d+", re.IGNORECASE)
#: Длиннее этого строка не может быть заголовком параграфа.
_MAX_HEADING_CHARS = 120


@dataclass(frozen=True)
class FullChapter:
    """Полная глава из MD: текст как в учебнике, папка рисунков и путь к MD."""

    text: str = ""
    image_dir: Path | None = None
    md_path: Path | None = None



def _heading_candidates(topic_title: str) -> tuple[list[str], str | None]:
    """Вернуть полный заголовок, название без «§ N.» и короткий «§ N»."""
    headings = [topic_title.strip()]
    section = re.match(r"^\s*§\s*(\d+)\s*[.)]?\s*(.*?)\s*$", topic_title)
    number = section.group(1) if section else None
    if section and section.group(2):
        headings.append(section.group(2))
    if section:
        headings.append(f"§ {number}")
    return list(dict.fromkeys(filter(None, headings))), number


def _find_md_section(
    md_path: Path, topic_title: str, *, allow_number_only: bool = False
) -> str:
    """Найти раздел текстовым заголовком, не выбирая его только по номеру."""
    headings, _ = _heading_candidates(topic_title)
    for heading in headings:
        if not _title_key(heading) and not allow_number_only:
            continue
        fragment = book_to_md.find_section(
            md_path, heading, max_chars=sys.maxsize
        )
        if fragment:
            return fragment
    return ""


def _title_key(text: str) -> str:
    """Ключ заголовка: без регистра, ё/е, номера параграфа и пунктуации."""
    lowered = str(text or "").casefold().replace("ё", "е").replace("\x00", "§")
    lowered = re.sub(r"§\s*\d+", " ", lowered)
    lowered = re.sub(r"[\W_]+", " ", lowered, flags=re.UNICODE)
    return " ".join(lowered.split())


def _section_number(line: str) -> int | None:
    """Номер параграфа, если строка — заголовок параграфа; иначе None."""
    match = _SECTION_HEAD_RE.match(line)
    if match:
        return int(match.group(1))
    stripped = line.strip()
    if not stripped or len(stripped) > _MAX_HEADING_CHARS:
        return None
    tail = _SECTION_TAIL_RE.search(stripped)
    if tail and stripped.upper() == stripped:
        # Номер стоит в конце строки: «… И ИХ ПРИМЕНЕНИЕ §13».
        return int(tail.group(1))
    return None


def _target_number(topic_title: str) -> int | None:
    """Номер параграфа из названия темы («§ 11. …» → 11)."""
    _, number = _heading_candidates(topic_title)
    return int(number) if number and str(number).isdigit() else None


def _title_words(key: str) -> set[str]:
    """Значимые слова заголовка: короткие союзы не идентифицируют тему."""
    return {word for word in key.split() if len(word) > 3}


def _heading_matches_title(candidate: str, title_keys: set[str]) -> bool:
    """Проверить, что строка действительно называет тему, а не только её номер."""
    candidate_key = _title_key(candidate)
    if candidate_key and candidate_key in title_keys:
        return True
    candidate_words = _title_words(candidate_key)
    if not candidate_words:
        return False
    for title_key in title_keys:
        title_words = _title_words(title_key)
        if title_words and len(candidate_words & title_words) / len(title_words) >= 0.6:
            return True
    return False


def _can_join_heading(line: str, following: str, title_keys: set[str]) -> bool:
    """Следующая строка — вероятное продолжение заголовка, а не тело главы."""
    following = following.strip()
    if not following or len(f"{line} {following}") > _MAX_HEADING_CHARS:
        return False
    if re.search(r"[.!?…]\s*$", following):
        return False
    line_words = _title_words(_title_key(line))
    if not line_words:
        return True
    return any(line_words & _title_words(title_key) for title_key in title_keys)


def _heading_index(
    lines: list[str], pages: list[int], toc_pages: set[int], topic_title: str
) -> int | None:
    """Строка с заголовком темы: номер допустим только вместе с названием."""
    variants, _ = _heading_candidates(topic_title)
    target = _target_number(topic_title)
    keys = {key for key in (_title_key(variant) for variant in variants) if key}
    needle = book_to_md._normalize_search(topic_title)
    numbered: list[int] = []
    loose: list[int] = []
    titled: list[int] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or _PAGE_MARKER_RE.match(stripped):
            continue
        following = lines[index + 1] if index + 1 < len(lines) else None
        if book_to_md._line_looks_like_toc(line, needle, following):
            continue
        heading = stripped
        if (
            following
            and not _PAGE_MARKER_RE.match(following.strip())
            and _can_join_heading(stripped, following, keys)
        ):
            heading = f"{stripped} {following.strip()}"
        found = _section_number(line) or _section_number(heading)
        line_key = _title_key(line)
        heading_key = _title_key(heading)
        covers_title = _heading_matches_title(line, keys) or _heading_matches_title(
            heading, keys
        )
        exact_title = bool(
            (line_key and line_key in keys) or (heading_key and heading_key in keys)
        )
        if target is not None and found == target and covers_title:
            # Страница с тремя «§» подряд похожа на оглавление, но заголовок
            # главы может стоять и на ней: такие совпадения держим про запас.
            if pages[index] in toc_pages:
                loose.append(index)
            else:
                numbered.append(index)
        elif exact_title:
            titled.append(index)
    if numbered:
        return numbered[0]
    if loose:
        return loose[0]
    return titled[0] if titled else None


def _page_start(pages: list[int], page: int) -> int:
    """Первая строка страницы MD."""
    try:
        return pages.index(page)
    except ValueError:
        return 0


def _chapter_bounds(
    lines: list[str], pages: list[int], start: int, number: int | None
) -> tuple[int, int]:
    """Границы главы: страница заголовка → страница следующего параграфа.

    Заголовок в MD стоит последней строкой страницы (разворот книги), поэтому
    глава начинается с начала этой страницы, а не со строки заголовка.
    """
    start_page = pages[start]
    first = start
    while first > 0 and pages[first - 1] == start_page:
        first -= 1
    end = len(lines)
    for index in range(start + 1, len(lines)):
        found = _section_number(lines[index])
        if found is None or found == number:
            continue
        if pages[index] > start_page:
            end = _page_start(pages, pages[index])
        else:
            end = index
        break
    return first, end


def _clean_chapter(chunk: list[str], heading: str, heading_key: str) -> str:
    """Убрать колонтитулы и маркеры страниц, сохранив строки и пустые строки."""
    kept: list[str] = []
    skip_header = False
    skip_joined_heading = False
    for index, raw in enumerate(chunk):
        if skip_joined_heading:
            skip_joined_heading = False
            continue
        line = raw.replace("\x00", "§").rstrip()
        stripped = line.strip()
        following = chunk[index + 1] if index + 1 < len(chunk) else ""
        line_key = _title_key(line)
        joined_key = _title_key(f"{line} {following}") if following else ""
        is_heading_line = bool(heading_key and line_key == heading_key)
        is_joined_heading = bool(
            heading_key and not is_heading_line and joined_key == heading_key
        )
        if _PAGE_MARKER_RE.match(stripped):
            skip_header = True
            continue
        if skip_header:
            if not stripped:
                continue
            if _PAGE_NUMBER_RE.match(stripped):
                continue
            if _CHAPTER_HEADER_RE.match(stripped) or is_heading_line or is_joined_heading:
                if is_joined_heading:
                    skip_joined_heading = True
                continue
            if re.fullmatch(r"§?\s*\d{1,3}", stripped):
                continue
            skip_header = False
        if is_heading_line or is_joined_heading:
            if is_joined_heading:
                skip_joined_heading = True
            # Повтор заголовка в колонтитуле: он уже стоит первым.
            continue
        if not stripped and kept and not kept[-1].strip():
            continue
        kept.append(line)
    while kept and not kept[0].strip():
        kept.pop(0)
    while kept and not kept[-1].strip():
        kept.pop()
    body = "\n".join(kept)
    title = heading.strip()
    if not title:
        return body
    return f"{title}\n\n{body}" if body else title


def extract_chapter_text(md_path: str | Path, topic_title: str) -> str:
    """Полная глава из MD: строки, пустые строки и ссылки на рисунки как есть.

    Ни кэша, ни конспекта: текст берётся из book.md, поэтому переносы строк и
    ``![рис. N.i](img/…)`` сохраняются — по ним и отправляются фотографии.
    """
    topic_title = str(topic_title or "").strip()
    if not topic_title:
        return ""
    path = Path(md_path)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        logger.warning("Не удалось прочитать MD учебника: %s", path)
        return ""
    pages = book_to_md._page_numbers(lines)
    toc_pages = book_to_md._toc_pages(lines, pages)
    start = _heading_index(lines, pages, toc_pages, topic_title)
    if start is None:
        return ""
    first, end = _chapter_bounds(lines, pages, start, _target_number(topic_title))
    # Заголовок — название темы: в MD он часто разорван («И ИХ ПРИМЕНЕНИЕ §13»)
    # или набран капсом, а тема уже пришла из оглавления чистым текстом.
    return _clean_chapter(lines[first:end], topic_title, _title_key(topic_title))


def _normalize_outline_title(text: str) -> str:
    """Нормализовать заголовок закладки PDF для сравнения с темой."""
    normalized = str(text).casefold().replace("ё", "е")
    normalized = re.sub(r"§\s*(\d+)", r"§ \1", normalized)
    return re.sub(r"\s+", " ", normalized).strip(" .")


def _outline_title_matches(entry_title: str, topic_title: str) -> bool:
    entry = _normalize_outline_title(entry_title)
    if not entry:
        return False
    variants, _ = _heading_candidates(topic_title)
    for variant in variants:
        candidate = _normalize_outline_title(variant)
        if candidate and (
            entry == candidate or entry.startswith(candidate + " ")
        ):
            return True
    return False


def _outline_section_range(
    document, topic_title: str
) -> tuple[int, int] | None:
    """Найти страницы главы по закладкам PDF: (первая, последняя)."""
    try:
        entries = document.get_toc(simple=True)
    except (RuntimeError, ValueError):
        return None
    for index, (level, title, page) in enumerate(entries):
        if not isinstance(page, int) or page < 1 or page > len(document):
            continue
        if not _outline_title_matches(str(title), topic_title):
            continue
        last_page = len(document)
        for next_level, _, next_page in entries[index + 1 :]:
            if (
                next_level <= level
                and isinstance(next_page, int)
                and next_page >= page
            ):
                last_page = next_page - 1 if next_page > page else page
                break
        return page, max(page, last_page)
    return None


def _find_pdf_section(pdf_path: Path, topic_title: str) -> str:
    """Прочитать весь параграф PDF, не останавливаясь на аванзаголовке."""
    with pymupdf.open(pdf_path) as document:
        outline = _outline_section_range(document, topic_title)
        if outline is not None:
            first_outline_page, last_outline_page = outline
            parts = [
                document[page_number - 1].get_text()
                for page_number in range(first_outline_page, last_outline_page + 1)
            ]
            outline_text = book_store._normalize_text(" ".join(parts)).strip()
            if outline_text and not book_to_md.is_toc_text(outline_text):
                return outline_text

    first_page = book_store.find_heading_page(pdf_path, topic_title)
    if first_page is None:
        return ""
    _, section_number = _heading_candidates(topic_title)
    parts: list[str] = []
    with pymupdf.open(pdf_path) as document:
        for page_number in range(first_page, len(document) + 1):
            text = document[page_number - 1].get_text()
            if page_number > first_page:
                header_number = book_store._section_number_from_header(text)
                if header_number is not None and header_number != section_number:
                    break
                marker = re.search(
                    r"(?m)^\s*[§\x00]\s*(\d+)\b[^\n]*", text
                )
                if marker and marker.group(1) != section_number:
                    if marker.start() <= 500:
                        break
                    # Внизу страницы издательство печатает заголовок следующего
                    # параграфа, но текущий продолжается на следующих страницах.
                    parts.append(text[: marker.start()])
                    continue
            parts.append(text)
    return book_store._normalize_text(" ".join(parts)).strip()


_CACHE_TABLE = "topic_context_cache"
_CACHE_LEGACY_TABLE = "topic_context_cache_legacy_20261130"


async def _ensure_topic_context_cache(db: aiosqlite.Connection) -> None:
    """Перевести кэш на ключ с учебником, не копируя старые неоднозначные строки."""
    await db.execute("BEGIN IMMEDIATE")
    try:
        cursor = await db.execute(f"PRAGMA table_info({_CACHE_TABLE})")
        columns = {str(row[1]) for row in await cursor.fetchall()}
        if columns and "textbook_id" not in columns:
            await db.execute(
                f"ALTER TABLE {_CACHE_TABLE} RENAME TO {_CACHE_LEGACY_TABLE}"
            )
        await db.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {_CACHE_TABLE} (
                user_id INTEGER NOT NULL,
                textbook_id INTEGER NOT NULL DEFAULT 0,
                topic_title TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(user_id, textbook_id, topic_title)
            )
            """
        )
        await db.commit()
    except aiosqlite.Error:
        await db.rollback()
        raise


async def _resolve_textbook_id(user_id: int, topic_title: str) -> int | None:
    """Вернуть единственный учебник ученика, где тема записана ровно так же."""
    async with aiosqlite.connect(textbook_crud.DB_PATH) as db:
        cursor = await db.execute(
            """
            SELECT DISTINCT t.textbook_id
            FROM topics AS t
            JOIN textbooks AS b ON b.id = t.textbook_id
            WHERE b.user_id = ? AND t.title = ?
            """,
            (user_id, topic_title),
        )
        rows = await cursor.fetchall()
    return int(rows[0][0]) if len(rows) == 1 else None


_LEGACY_CONTEXT_BOOKS: dict[tuple[str, int, str], dict] = {}


async def _legacy_context_book(user_id: int, topic_title: str) -> dict | None:
    """Совместимость с предшествующей схемой без ``topics``; не для обычного пути."""
    key = (str(textbook_crud.DB_PATH), user_id, topic_title)
    cached = _LEGACY_CONTEXT_BOOKS.get(key)
    if cached is not None:
        return cached
    books = [
        book
        for book in await textbook_crud.get_textbooks(user_id)
        if isinstance(book, dict)
    ]
    if len(books) == 1:
        book = books[0]
    else:
        matched = []
        for candidate in books:
            md_path = _md_path_from(candidate)
            if md_path is not None and _find_md_section(md_path, topic_title):
                matched.append(candidate)
        if len(matched) != 1:
            return None
        book = matched[0]
    _LEGACY_CONTEXT_BOOKS[key] = book
    return book


async def _read_cached(
    user_id: int, textbook_id: int, topic_title: str
) -> str | None:
    try:
        async with aiosqlite.connect(textbook_crud.DB_PATH) as db:
            await _ensure_topic_context_cache(db)
            cursor = await db.execute(
                f"""
                SELECT text FROM {_CACHE_TABLE}
                WHERE user_id = ? AND textbook_id = ? AND topic_title = ?
                """,
                (user_id, textbook_id, topic_title),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        text = str(row[0])
        if book_to_md.is_toc_text(text):
            logger.info("В кэше контекста была строка оглавления — перечитываю")
            return None
        return text
    except aiosqlite.Error:
        logger.warning("Не удалось прочитать кэш контекста", exc_info=True)
        return None


async def _write_cached(
    user_id: int, textbook_id: int, topic_title: str, text: str
) -> None:
    try:
        async with aiosqlite.connect(textbook_crud.DB_PATH) as db:
            await _ensure_topic_context_cache(db)
            await db.execute(
                f"""
                INSERT INTO {_CACHE_TABLE} (user_id, textbook_id, topic_title, text)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id, textbook_id, topic_title) DO UPDATE SET
                    text = excluded.text,
                    created_at = CURRENT_TIMESTAMP
                """,
                (user_id, textbook_id, topic_title, text),
            )
            await db.commit()
    except aiosqlite.Error:
        logger.warning("Не удалось записать кэш контекста", exc_info=True)


def _summary_chunks(text: str) -> list[str]:
    """Разбить длинный раздел на части 12000 с перекрытием 300."""
    step = SUMMARY_CHUNK_CHARS - SUMMARY_OVERLAP_CHARS
    chunks = []
    for start in range(0, len(text), step):
        chunks.append(text[start : start + SUMMARY_CHUNK_CHARS])
        if start + SUMMARY_CHUNK_CHARS >= len(text):
            break
    return chunks


async def _ask_for_summary(chunk: str) -> str:
    """Совместимость: старый llm.ask не принимает reasoning_effort."""
    system = (
        "Выдели 5-7 опорных пунктов из фрагмента учебника: определения, "
        "формулы и примеры. Опирайся только на этот фрагмент."
    )
    try:
        return await llm.ask(
            system=system,
            user=chunk,
            reasoning_effort="low",
            max_tokens=800,
        )
    except TypeError as error:
        if "reasoning_effort" not in str(error):
            raise
        return await llm.ask(system=system, user=chunk, max_tokens=800)


async def _summarize_section(text: str) -> str:
    summaries = []
    for chunk in _summary_chunks(text):
        summary = (await _ask_for_summary(chunk)).strip()
        if summary:
            summaries.append(summary)
    return SUMMARY_PREFIX + "\n" + "\n".join(summaries)


_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")


def _clean_node_body(text) -> str:
    cleaned = _MD_IMAGE_RE.sub("", str(text or ""))
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _toc_node_context(textbook_id: int, topic_title: str) -> str:
    """Текст параграфа из уже разобранного дерева ``toc_nodes``, без обращения к MD/PDF."""
    try:
        book_id = int(textbook_id)
    except (TypeError, ValueError):
        return ""
    if book_id <= 0 or not str(topic_title or "").strip():
        return ""

    db_file = Path(textbook_crud.DB_PATH).resolve().as_posix()
    try:
        connection = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=5)
        try:
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='toc_nodes'"
            ).fetchone()
            if not exists:
                return ""
            rows = connection.execute(
                """
                SELECT id, parent_id, level, number, title, body, exercises
                FROM toc_nodes
                WHERE textbook_id = ? AND level IN ('section', 'item')
                ORDER BY position, id
                """,
                (book_id,),
            ).fetchall()
        finally:
            connection.close()
    except sqlite3.Error:
        logger.warning("Не удалось прочитать дерево оглавлений книги %s", book_id, exc_info=True)
        return ""

    children_by_parent: dict[int, list[tuple]] = {}
    for row in rows:
        if row[1]:
            children_by_parent.setdefault(int(row[1]), []).append(row)

    target_key = _title_key(topic_title)
    target_words = _title_words(target_key)
    target_number = _target_number(topic_title)

    best_row = None
    best_text = ""
    best_score = 0.0
    for row in rows:
        _, _, level, number, title, body, exercises = row
        node_key = _title_key(title)
        node_words = _title_words(node_key)
        overlap = (
            len(target_words & node_words) / len(target_words)
            if target_words
            else (1.0 if node_key and node_key == target_key else 0.0)
        )
        if overlap < 0.5 and not (node_key and node_key == target_key):
            continue
        score = overlap * 100
        if target_number is not None and str(number).strip() == str(target_number):
            score += 15
        if level == "section":
            score += 2

        body_text = _clean_node_body(body)
        exercises_text = _clean_node_body(exercises)
        children = children_by_parent.get(int(row[0]), []) if level == "section" else []
        if level == "section" and not body_text and children:
            body_text = "\n\n".join(
                part
                for part in (
                    f"{child[3]}. {child[4]}\n{_clean_node_body(child[5])}".strip()
                    if _clean_node_body(child[5])
                    else ""
                    for child in children
                )
                if part
            )
            exercises_text = "\n\n".join(
                text for text in (_clean_node_body(child[6]) for child in children) if text
            )

        full_text = str(title or "").strip()
        if body_text:
            full_text = f"{full_text}\n\n{body_text}" if full_text else body_text
        if exercises_text:
            full_text = f"{full_text}\n\nУпражнения\n\n{exercises_text}"
        if len(full_text.strip()) < 60:
            continue
        score += 5
        if score > best_score:
            best_score = score
            best_row = row
            best_text = full_text.strip()

    return best_text if best_row is not None and best_score >= 50 else ""


async def get_topic_context(
    user_id: int,
    topic_title: str,
    max_chars: int = DEFAULT_MAX_CHARS,
    textbook_id: int | None = None,
) -> str:
    """Вернуть контекст только из однозначно разрешённого учебника ученика."""
    topic_title = topic_title.strip()
    if max_chars <= 0 or not topic_title:
        return ""

    requested_textbook_id = textbook_id
    legacy_number_only = False
    try:
        if textbook_id is None:
            textbook_id = await _resolve_textbook_id(user_id, topic_title)
        if textbook_id is None:
            return ""
        book = await textbook_crud.get_textbook(user_id, int(textbook_id))
    except (TypeError, ValueError):
        logger.warning("Не удалось получить учебник для контекста", exc_info=True)
        return ""
    except aiosqlite.Error:
        if requested_textbook_id is not None:
            logger.warning("Не удалось получить учебник для контекста", exc_info=True)
            return ""
        try:
            book = await _legacy_context_book(user_id, topic_title)
            textbook_id = int((book or {}).get("id"))
        except (aiosqlite.Error, TypeError, ValueError):
            logger.warning("Не удалось получить учебник для контекста", exc_info=True)
            return ""
        if not isinstance(book, dict):
            return ""
        legacy_number_only = True
    if not isinstance(book, dict):
        return ""
    textbook_id = int(textbook_id)

    cached = await _read_cached(user_id, textbook_id, topic_title)
    if cached is not None:
        return cached

    node_text = await asyncio.to_thread(_toc_node_context, textbook_id, topic_title)
    if node_text:
        result = _smart_excerpt(node_text, max_chars)
        await _write_cached(user_id, textbook_id, topic_title, result)
        return result

    local_path = str(book.get("local_path") or "").strip()
    if not local_path:
        return ""
    pdf_path = Path(local_path)
    if not pdf_path.is_file():
        return ""

    md_path = pdf_path.with_suffix(".md")
    if not md_path.is_file():
        try:
            converted = await book_to_md.convert(pdf_path, pdf_path.parent)
            generated_path = Path(str(converted.get("md_path") or md_path))
            if generated_path != md_path and generated_path.is_file():
                # book_to_md пишет book.md; контракт контекста — <имя PDF>.md.
                generated_path.replace(md_path)
        except (OSError, RuntimeError, ValueError):
            logger.warning("Не удалось преобразовать учебник в MD", exc_info=True)

    fragment = ""
    if md_path.is_file():
        try:
            fragment = _find_md_section(
                md_path, topic_title, allow_number_only=legacy_number_only
            )
        except OSError:
            logger.warning("Не удалось прочитать MD учебника", exc_info=True)

    try:
        pdf_fragment = await asyncio.to_thread(
            _find_pdf_section, pdf_path, topic_title
        )
        if len(pdf_fragment) > len(fragment):
            fragment = pdf_fragment
    except (OSError, RuntimeError, ValueError):
        if not fragment:
            logger.warning("Не удалось извлечь полную главу из PDF", exc_info=True)

    if not fragment:
        try:
            fragment = await asyncio.to_thread(
                book_store.extract_chapter,
                pdf_path,
                topic_title,
                max_chars=sys.maxsize,
            )
        except (OSError, RuntimeError, ValueError):
            logger.warning("Не удалось извлечь главу из PDF", exc_info=True)
            return ""
    if not fragment:
        return ""

    result = (
        await _summarize_section(fragment) if len(fragment) > max_chars else fragment
    )
    await _write_cached(user_id, textbook_id, topic_title, result)
    return result


def _md_path_from(book: dict) -> Path | None:
    """Путь к MD рядом с PDF учебника; None, если файла нет."""
    local_path = str(book.get("local_path") or "").strip()
    if not local_path:
        return None
    try:
        md_path = Path(local_path).expanduser().with_suffix(".md")
    except (OSError, ValueError):
        return None
    return md_path if md_path.is_file() else None


async def get_full_chapter(
    user_id: int, topic_title: str, textbook_id: int | None = None
) -> FullChapter:
    """Полная глава из MD однозначно разрешённого учебника, без кэша и PDF."""
    topic_title = str(topic_title or "").strip()
    if not topic_title:
        return FullChapter()
    try:
        if textbook_id is None:
            textbook_id = await _resolve_textbook_id(user_id, topic_title)
        if textbook_id is None:
            return FullChapter()
        book = await textbook_crud.get_textbook(user_id, int(textbook_id))
    except (aiosqlite.Error, TypeError, ValueError):
        logger.warning("Не удалось получить учебник для полной главы", exc_info=True)
        return FullChapter()
    if not isinstance(book, dict):
        return FullChapter()

    md_path = _md_path_from(book)
    if md_path is None:
        return FullChapter()
    text = extract_chapter_text(md_path, topic_title)
    return FullChapter(text, md_path.parent, md_path) if text else FullChapter()


#: Обрезка входа отключена по решению владельца: глава уходит в модель
#: целиком, а сжимает её сам пересказ (промпт держит 900 символов). Экономию
#: даёт общий кэш: каждая глава оплачивается один раз на всех учеников.
#: 0 — без обрезки.
EXCERPT_CHARS = 0

#: Строки, которые нельзя потерять при сжатии: определения, формулы, правила.
_KEY_LINE_RE = re.compile(
    r"(§\s*\d|\bназыва(?:ется|ются|ют)\b|\bопределени|\bформул|\bправил|\bзакон"
    r"|=|\bобознача(?:ется|ют)\b|\bединиц)",
    re.IGNORECASE,
)


def _smart_excerpt(text: str, limit: int) -> str:
    """Начало главы плюс ключевые строки из остатка — в пределах ``limit``.

    Середина главы не уходит целиком, но определения и формулы из неё
    подтягиваются отдельным блоком: иначе пересказ терял бы смысл.
    """
    if limit <= 0 or len(text) <= limit:
        return text
    head_limit = int(limit * 0.65)
    head = _truncate_by_paragraph(text, head_limit)
    room = limit - len(head)
    if room <= 80:
        return head
    kept: list[str] = []
    for line in text[len(head):].splitlines():
        line = line.strip()
        if not line or len(line) < 12 or len(line) > 300:
            continue
        if not _KEY_LINE_RE.search(line):
            continue
        if len(line) + 1 > room:
            continue
        kept.append(line)
        room -= len(line) + 1
    if not kept:
        return head
    return f"{head}\n\nКлючевое из остальной главы:\n" + "\n".join(kept)


def _truncate_by_paragraph(text: str, limit: int) -> str:
    """Обрезать текст по границе абзаца (или строки), не разрывая слово."""
    if limit <= 0 or len(text) <= limit:
        return text
    window = text[:limit]
    floor = int(limit * 0.6)
    for separator in ("\n\n", "\n"):
        position = window.rfind(separator)
        if position >= floor:
            return window[:position].rstrip()
    position = window.rfind(" ")
    return (window[:position] if position > 0 else window).rstrip()


async def get_chapter_excerpt(
    user_id: int,
    topic_title: str,
    textbook_id: int | None = None,
    limit: int = EXCERPT_CHARS,
) -> str:
    """Текст главы из MD без обращения к модели, обрезанный до ``limit``.

    Дешёвая замена :func:`get_topic_context` для режимов, которым нужен
    материал главы: у той функции длинная глава сначала пересказывается
    моделью по частям, и это отдельные платные вызовы.
    """
    topic_title = str(topic_title or "").strip()
    if not topic_title:
        return ""
    try:
        if textbook_id is None:
            textbook_id = await _resolve_textbook_id(user_id, topic_title)
        if textbook_id is None:
            return ""
        book = await textbook_crud.get_textbook(user_id, int(textbook_id))
    except (aiosqlite.Error, TypeError, ValueError):
        logger.warning("Не удалось получить учебник для фрагмента главы", exc_info=True)
        return ""
    if not isinstance(book, dict):
        return ""
    node_text = await asyncio.to_thread(_toc_node_context, int(textbook_id), topic_title)
    if node_text:
        return _smart_excerpt(node_text, limit or DEFAULT_MAX_CHARS)
    md_path = _md_path_from(book)
    if md_path is None:
        return ""
    try:
        text = extract_chapter_text(md_path, topic_title)
    except OSError:
        logger.warning("Не удалось прочитать MD для фрагмента главы", exc_info=True)
        return ""
    return _smart_excerpt(text, limit)


async def resolve_textbook_id(user_id: int, topic_title: str) -> int | None:
    """Единственный учебник ученика, где тема записана ровно так же."""
    return await _resolve_textbook_id(user_id, topic_title)

