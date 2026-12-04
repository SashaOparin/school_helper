"""Локальное хранение и чтение PDF-учебников через PyMuPDF."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import datetime
from pathlib import Path
import re
import shutil
import tempfile

import pymupdf

from db import textbook_crud

MAX_PDF_SIZE = 25 * 1024 * 1024

logger = logging.getLogger(__name__)

STATUS_LABELS = {
    "ready": "текст готов",
    "processing": "распознаётся",
    "error": "ошибка распознавания",
}


def storage_root() -> Path:
    """Вернуть <корень репозитория>/storage/books, создав каталог."""
    root = Path(__file__).resolve().parent.parent / "storage" / "books"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _analyze_document(document) -> dict:
    pages = len(document)
    text_pages = sum(bool(page.get_text().strip()) for page in document)
    return {
        "pages": pages,
        "text_pages": text_pages,
        "has_text": text_pages > 0,
    }


def _save_pdf_sync(user_id: int, data: bytes) -> dict:
    try:
        with pymupdf.open(stream=data, filetype="pdf") as document:
            analysis = _analyze_document(document)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("Файл не является читаемым PDF.") from exc

    digest = hashlib.sha256(data).hexdigest()
    user_dir = storage_root() / str(user_id)
    user_dir.mkdir(parents=True, exist_ok=True)
    path = user_dir / f"{digest[:12]}.pdf"

    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=user_dir, prefix=".upload-", suffix=".pdf", delete=False
        ) as temporary:
            temporary.write(data)
            temporary_path = Path(temporary.name)
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)

    return {
        "path": str(path),
        "sha256": digest,
        "size": len(data),
        **analysis,
    }


async def save_pdf(user_id: int, filename: str, data: bytes) -> dict:
    """Проверить и сохранить PDF как <user_id>/<sha256[:12]>.pdf."""
    if not isinstance(data, bytes) or not data:
        raise ValueError("Файл пустой или не является PDF.")
    if len(data) > MAX_PDF_SIZE:
        raise ValueError("PDF больше 25 МБ.")
    if not data.startswith(b"%PDF-"):
        raise ValueError("Файл не является PDF.")
    # Имя файла не участвует в пути: содержимое адресуется хешем.
    _ = filename
    return await asyncio.to_thread(_save_pdf_sync, user_id, data)


def analyze_pdf(path: str | Path) -> dict:
    """Вернуть число страниц и страниц с извлечённым текстовым слоем."""
    try:
        with pymupdf.open(path) as document:
            return _analyze_document(document)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"Не удалось открыть PDF: {path}") from exc


def _normalize_text(text: str) -> str:
    """Сжать пробелы и восстановить знак §, который некоторые PDF отдают NUL."""
    text = text.replace("\x00", "§").replace("\u00ad", "")
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"§\s*", "§ ", text)
    return text.strip()


def find_heading_page(path: str | Path, heading: str) -> int | None:
    """Найти заголовок и вернуть однобазовый номер страницы либо None."""
    needle = _normalize_text(str(heading or "")).casefold()
    if not needle:
        return None

    candidates = [needle]
    section = re.match(r"^§ (\d+)\b", needle)
    section_number = section.group(1) if section else None
    if section:
        candidates.append(f"§ {section_number}")

    try:
        fallback = None
        with pymupdf.open(path) as document:
            for index, page in enumerate(document):
                text = page.get_text()
                if (
                    section_number is not None
                    and _section_number_from_header(text) == section_number
                ):
                    return index + 1
                haystack = _normalize_text(text).casefold()
                for candidate in candidates:
                    start = haystack.find(candidate)
                    while start != -1:
                        end = start + len(candidate)
                        if candidate[-1].isdigit() and end < len(haystack):
                            if haystack[end].isdigit():
                                start = haystack.find(candidate, start + 1)
                                continue
                        # В конце предыдущего разворота издательство иногда
                        # печатает аванзаголовок следующего параграфа.
                        if start <= 500:
                            return index + 1
                        if fallback is None:
                            fallback = index + 1
                        start = haystack.find(candidate, start + 1)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"Не удалось открыть PDF: {path}") from exc
    return fallback


def _section_number_from_header(text: str) -> str | None:
    """Прочитать «§ N» в шапке, включая PDF, где знак § не извлекается."""
    lines = text.splitlines()[:6]
    for index, raw_line in enumerate(lines):
        line = raw_line.strip()
        marked = re.match(r"^[§\x00]\s*(\d{1,3})\b", line)
        if marked:
            return marked.group(1)
        if index >= 2 and re.fullmatch(r"\d{1,3}", line):
            previous = " ".join(lines[:index])
            if any(char.isalpha() for char in previous):
                # Обычный номер страницы — первая строка; номер параграфа
                # в этом издании стоит отдельной строкой после его названия.
                return line
    return None


def _starts_new_section(text: str) -> bool:
    return _section_number_from_header(text) is not None


def extract_chapter(
    path: str | Path, heading: str, max_chars: int = 8000
) -> str:
    """Вернуть до четырёх страниц главы, останавливаясь перед следующей «§ N»."""
    if max_chars <= 0:
        return ""
    first_page = find_heading_page(path, heading)
    if first_page is None:
        return ""

    parts: list[str] = []
    try:
        with pymupdf.open(path) as document:
            last_page = min(first_page + 3, len(document))
            for page_number in range(first_page, last_page + 1):
                text = document[page_number - 1].get_text()
                if page_number > first_page and _starts_new_section(text):
                    break
                marker = None
                if page_number > first_page:
                    marker = re.search(
                        r"(?m)^\s*[§\x00]\s*\d+\b[^\n]*", text
                    )
                if marker:
                    parts.append(text[: marker.start()])
                    break
                parts.append(text)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"Не удалось открыть PDF: {path}") from exc
    return _normalize_text(" ".join(parts))[:max_chars].strip()


def extract_pages_text(
    path: str | Path, from_page: int, to_page: int
) -> str:
    """Извлечь текст с from_page по to_page включительно (нумерация с единицы)."""
    if from_page < 1 or to_page < from_page:
        raise ValueError("Диапазон страниц должен начинаться с 1 и быть возрастающим.")
    try:
        with pymupdf.open(path) as document:
            if from_page > len(document):
                return ""
            last_page = min(to_page, len(document))
            text = " ".join(
                document[page_number - 1].get_text()
                for page_number in range(from_page, last_page + 1)
            )
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"Не удалось открыть PDF: {path}") from exc
    return _normalize_text(text)


def format_size(size: int) -> str:
    """Размер файла по-русски: «12,3 МБ»."""
    size = max(int(size or 0), 0)
    for unit, factor in (("ГБ", 1024**3), ("МБ", 1024**2), ("КБ", 1024)):
        if size >= factor:
            value = f"{size / factor:.1f}".replace(".", ",")
            return f"{value} {unit}"
    return f"{size} Б"


def _format_date(created_at: object) -> str:
    raw = str(created_at or "").strip()
    if not raw:
        return "дата неизвестна"
    try:
        return datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S").strftime("%d.%m.%Y")
    except ValueError:
        return raw[:10]


def _book_path(user_id: int, local_path: str) -> Path | None:
    """Путь к файлу книги, только если он лежит в папке этого ученика."""
    if not str(local_path or "").strip():
        return None
    try:
        root = (storage_root() / str(user_id)).resolve()
        path = Path(local_path).resolve()
        path.relative_to(root)
    except (OSError, ValueError):
        return None
    return path


async def list_user_books(user_id: int, *, include_pending: bool = False) -> list[dict]:
    """Загруженные PDF ученика: предмет, название, размер, дата, статус."""
    books = await textbook_crud.get_textbooks(user_id)
    result: list[dict] = []
    for book in books:
        local_path = str(book.get("local_path") or "")
        if not local_path and (
            not include_pending or not await textbook_crud.get_topics(int(book["id"]))
        ):
            continue
        size = 0
        exists = False
        try:
            size = Path(local_path).stat().st_size
            exists = True
        except OSError:
            exists = False
        status = str(book.get("status") or textbook_crud.STATUS_READY)
        result.append(
            {
                "id": int(book["id"]),
                "subject": str(book.get("subject") or ""),
                "title": str(book.get("title") or ""),
                "local_path": local_path,
                "size": size,
                "size_text": format_size(size) if exists else "—",
                "date": str(book.get("created_at") or ""),
                "date_text": _format_date(book.get("created_at")),
                "status": status,
                "status_text": STATUS_LABELS.get(status, status) if local_path else "нужен PDF",
                "exists": exists,
            }
        )
    return result


def _delete_book_files_sync(path: Path) -> bool:
    """Удалить PDF, его Markdown и папку ученика, если других книг не осталось."""
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        logger.warning("Не удалось удалить PDF учебника: %s", path, exc_info=True)
        return False

    try:
        path.with_suffix(".md").unlink()
    except OSError:
        pass

    directory = path.parent
    try:
        has_other_books = any(directory.glob("*.pdf"))
    except OSError:
        has_other_books = True
    if not has_other_books:
        # Папка ученика хранит ещё img/ и book.md — убираем её целиком.
        shutil.rmtree(directory, ignore_errors=True)
    return True


async def delete_book_files(user_id: int, textbook_id: int) -> bool:
    """Удалить файлы учебника; False, если книги нет или файл уже отсутствует."""
    book = await textbook_crud.get_textbook(user_id, textbook_id)
    if book is None:
        return False
    path = _book_path(user_id, str(book.get("local_path") or ""))
    if path is None:
        return False
    return await asyncio.to_thread(_delete_book_files_sync, path)
