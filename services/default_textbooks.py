"""Publish class textbooks and add them to pupils' libraries."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import re
from base64 import b64encode
from pathlib import Path
from tempfile import TemporaryDirectory

import aiosqlite
import pymupdf

from db import programs_crud, textbook_crud
from services import book_store, book_to_md, textbook_recognition
from services.file_guard import validate_pdf_bytes


CATALOG_OWNER = 0
PROGRAM_SOURCE = "default_textbook"
#: Каталог живёт на сервере и не скачивается ботом через Telegram,
#: поэтому лимит 20 МБ (лимит загрузки ученика) к нему не применяется.
CATALOG_MAX_PDF_BYTES = 80 * 1024 * 1024

_HEADING_START = re.compile(
    r"^(?:§\s*\d+(?:\.\d+)*|(?:глава|раздел)\s+(?:\d+|[IVXLCDM]+))"
    r"(?=$|[\s.:–—-])[\s.:–—-]*(?P<title>.*)$",
    re.IGNORECASE,
)
_HEADING_END = re.compile(r"^(?P<title>.+?)\s+§\s*(?P<number>\d+)\.?$")
_PAGE_MARKER = re.compile(r"^##[ \t]+Страница[ \t]+\d+[ \t]*$", re.MULTILINE)


def subject_key(value: str) -> str:
    return " ".join(value.split()).casefold()


def find_chapters_in_md(md_path: Path) -> list[str]:
    """Use actual numbered headings from the extracted text."""
    markdown = md_path.read_text(encoding="utf-8")
    headings: dict[str, str] = {}

    for page in _PAGE_MARKER.split(markdown):
        lines = [" ".join(line.split()) for line in page.splitlines() if line.strip()]
        if any(
            line.casefold().rstrip(".:") in {"оглавление", "содержание"}
            for line in lines[:5]
        ):
            continue

        for index, line in enumerate(lines):
            match = _HEADING_START.fullmatch(line)
            if match:
                title = match["title"].strip()
                heading = line
                if not title and index + 1 < len(lines):
                    title = lines[index + 1]
                    if (
                        _HEADING_START.fullmatch(title)
                        or title.startswith(("#", "[", "!["))
                        or title.endswith((".", "!", "…"))
                    ):
                        continue
                    heading = f"{line} {title}"
            else:
                tail = _HEADING_END.fullmatch(line)
                if tail is None or not tail["title"].isupper():
                    continue
                title = tail["title"]
                heading = f"§ {tail['number']}. {title}"

            if len(heading) > 160 or not any(char.isalpha() for char in title):
                continue
            if re.search(r"(?:\.\s*){3,}\d+$|…+\s*\d+$", heading):
                continue
            headings.setdefault(heading.casefold(), heading)

    return list(headings.values())


async def prepare_pdf(source: Path) -> Path:
    """Store the PDF, Markdown and figures together in the catalog."""
    with source.open("rb") as file:
        data = file.read(CATALOG_MAX_PDF_BYTES + 1)
    verdict = validate_pdf_bytes(data, CATALOG_MAX_PDF_BYTES)
    if not verdict["ok"]:
        raise ValueError(f"PDF отклонён: {verdict['reason']}")

    root = book_store.storage_root() / str(CATALOG_OWNER)
    root.mkdir(parents=True, exist_ok=True)
    directory = root / hashlib.sha256(data).hexdigest()
    pdf = directory / "book.pdf"
    markdown = pdf.with_suffix(".md")

    if pdf.is_file() and markdown.is_file():
        return pdf

    with TemporaryDirectory(dir=root) as temporary:
        staging = Path(temporary) / "book"
        staging.mkdir()
        staged_pdf = staging / "book.pdf"
        staged_pdf.write_bytes(data)
        converted = await book_to_md.convert(staged_pdf, staging)
        if not converted["chars"]:
            raise ValueError("Из PDF не удалось получить текст.")

        try:
            staging.rename(directory)
        except OSError:
            # Another import of the same PDF may have finished first.
            if not (pdf.is_file() and markdown.is_file()):
                raise
    return pdf


async def read_chapters(pdf: Path, toc_page: int | None = None) -> list[str]:
    with pymupdf.open(pdf) as document:
        if toc_page is None:
            titles = textbook_recognition.bookmark_titles(document)
        else:
            if not 1 <= toc_page <= document.page_count:
                raise ValueError("--toc-page должен быть номером страницы PDF.")

            page = document[toc_page - 1]
            image = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False)
            image_data = b64encode(image.tobytes("png")).decode("ascii")

    if toc_page is not None:
        topics = await textbook_recognition.recognize_toc(
            f"data:image/png;base64,{image_data}"
        )
        titles = [topic["title"] for topic in topics]

    chapters = list(dict.fromkeys(" ".join(title.split()) for title in titles if title.strip()))
    if not chapters and toc_page is None:
        chapters = find_chapters_in_md(pdf.with_suffix(".md"))
    if not chapters:
        raise ValueError(
            "Главы не найдены. Укажи страницу оглавления через --toc-page "
            "или передай заголовки через --chapters."
        )
    return chapters


async def publish_book(grade: int, subject: str, book_id: int) -> None:
    program_id = await programs_crud.create_program(
        name=f"{subject} · {grade} класс", grade=grade, source=PROGRAM_SOURCE
    )
    await programs_crud.assign_textbook_to_program(program_id, book_id)

    async with aiosqlite.connect(textbook_crud.DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute(
            """
            SELECT p.id, i.subject
            FROM programs AS p
            JOIN program_items AS i ON i.program_id = p.id
            WHERE p.grade = ? AND p.source = ? AND p.status = 'active'
            """,
            (grade, PROGRAM_SOURCE),
        )
        previous = [
            (old_id,)
            for old_id, old_subject in await cursor.fetchall()
            if subject_key(old_subject) == subject_key(subject)
        ]
        await db.executemany(
            """
            UPDATE programs SET status = 'archived', updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            previous,
        )
        await db.execute(
            "UPDATE programs SET status = 'active', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (program_id,),
        )
        await db.commit()


_PART_RE = re.compile(r"(?:часть|ч\.)\s*(\d+)", re.IGNORECASE)


def _part_number(*values) -> int | None:
    for value in values:
        match = _PART_RE.search(str(value or ""))
        if match:
            return int(match.group(1))
    return None


async def _copy_book_structure(db, source_id: int, new_id: int, tables: set[str]) -> None:
    """Перенести в копию учебника дерево оглавлений, вердикт структуры и сдвиг страниц."""
    if "toc_nodes" in tables:
        cursor = await db.execute(
            """
            SELECT id, parent_id, level, number, title, body, exercises,
                   position, page_start, page_end
            FROM toc_nodes
            WHERE textbook_id = ?
            ORDER BY id
            """,
            (source_id,),
        )
        rows = await cursor.fetchall()
        if rows:
            id_map: dict[int, int] = {}
            for old_id, parent_id, level, number, title, body, exercises, position, page_start, page_end in rows:
                new_parent = id_map.get(int(parent_id)) if parent_id else parent_id
                insert_cur = await db.execute(
                    """
                    INSERT INTO toc_nodes
                        (textbook_id, parent_id, level, number, title, body, exercises,
                         position, page_start, page_end)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (new_id, new_parent, level, number, title, body, exercises, position, page_start, page_end),
                )
                id_map[int(old_id)] = int(insert_cur.lastrowid)

    if "structure_ok" in tables:
        await db.execute(
            """
            INSERT OR REPLACE INTO structure_ok (textbook_id, ok, checked_at)
            SELECT ?, ok, CURRENT_TIMESTAMP FROM structure_ok WHERE textbook_id = ?
            """,
            (new_id, source_id),
        )
    if "page_offsets" in tables:
        await db.execute(
            """
            INSERT OR REPLACE INTO page_offsets (textbook_id, offset, checked)
            SELECT ?, offset, checked FROM page_offsets WHERE textbook_id = ?
            """,
            (new_id, source_id),
        )


async def _copy_topics_or_tree(db, source_id: int, new_id: int, tables: set[str]) -> None:
    cursor = await db.execute(
        "SELECT COUNT(*) FROM topics WHERE textbook_id = ?", (source_id,)
    )
    (topic_count,) = await cursor.fetchone()
    if topic_count:
        await db.execute(
            """
            INSERT INTO topics (textbook_id, position, title)
            SELECT ?, position, title FROM topics WHERE textbook_id = ?
            """,
            (new_id, source_id),
        )
        return
    if "toc_nodes" not in tables:
        return
    cursor = await db.execute(
        """
        SELECT number, title FROM toc_nodes
        WHERE textbook_id = ? AND level = 'section'
        ORDER BY parent_id, position, id
        """,
        (source_id,),
    )
    sections = await cursor.fetchall()
    for position, (number, title) in enumerate(sections):
        topic_title = f"§ {number}. {title}" if str(number).strip() else str(title)
        await db.execute(
            "INSERT INTO topics (textbook_id, position, title) VALUES (?, ?, ?)",
            (new_id, position, topic_title),
        )


async def give_default_books(user_id: int) -> None:
    """Add the published default books for subjects without a personal PDF."""
    if not Path(textbook_crud.DB_PATH).is_file():
        return

    async with aiosqlite.connect(textbook_crud.DB_PATH) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        cursor = await db.execute(
            """
            SELECT name FROM sqlite_master
            WHERE type = 'table' AND name IN ('toc_nodes', 'structure_ok', 'page_offsets')
            """
        )
        tables = {row[0] for row in await cursor.fetchall()}
        await db.execute("BEGIN IMMEDIATE")

        cursor = await db.execute(
            """
            SELECT DISTINCT b.id, i.subject, b.title, b.author, b.local_path
            FROM programs AS p
            JOIN program_items AS i ON i.program_id = p.id
            JOIN textbooks AS b ON b.id = i.textbook_id
            WHERE p.source = ? AND p.status = 'active'
              AND b.status = 'ready'
            ORDER BY b.id
            """,
            (PROGRAM_SOURCE,),
        )
        defaults = await cursor.fetchall()
        if not defaults:
            return

        cursor = await db.execute(
            "SELECT subject, local_path, title, author FROM textbooks WHERE user_id = ?",
            (user_id,),
        )
        existing_by_subject: dict[str, list[tuple[str, str, str]]] = {}
        for subject, path, title, author in await cursor.fetchall():
            existing_by_subject.setdefault(subject_key(subject), []).append(
                (str(path or ""), str(title or ""), str(author or ""))
            )
        subjects = {
            key
            for key, rows in existing_by_subject.items()
            if any(path and Path(path).is_file() for path, _, _ in rows)
        }

        default_paths: dict[str, set[str]] = {}
        for _, subject, _, _, path in defaults:
            if path:
                default_paths.setdefault(subject_key(subject), set()).add(str(path))

        seen_sources: set[int] = set()
        for source_id, subject, title, author, path in defaults:
            source_id = int(source_id)
            if source_id in seen_sources:
                continue
            seen_sources.add(source_id)
            key = subject_key(subject)
            if not path or not Path(path).is_file():
                continue

            part = _part_number(title, author)
            existing = existing_by_subject.setdefault(key, [])
            default_paths_for_key = default_paths.get(key, set())

            if part is None:
                if key in subjects:
                    continue
            else:
                personal_whole = any(
                    existing_path
                    and existing_path not in default_paths_for_key
                    and _part_number(existing_title, existing_author) is None
                    for existing_path, existing_title, existing_author in existing
                )
                if personal_whole:
                    continue
                if any(existing_path == path for existing_path, _, _ in existing):
                    continue
                if any(
                    _part_number(existing_title, existing_author) == part
                    for existing_path, existing_title, existing_author in existing
                    if existing_path in default_paths_for_key
                ):
                    continue

            cursor = await db.execute(
                """
                INSERT INTO textbooks
                    (user_id, owner_user_id, subject, title, author, local_path, status)
                VALUES (?, ?, ?, ?, ?, ?, 'ready')
                """,
                (user_id, user_id, subject, title, author, path),
            )
            new_id = int(cursor.lastrowid)
            await _copy_topics_or_tree(db, source_id, new_id, tables)
            await _copy_book_structure(db, source_id, new_id, tables)
            existing.append((str(path), str(title or ""), str(author or "")))
            if part is None:
                subjects.add(key)

        await db.commit()


async def main() -> None:
    parser = argparse.ArgumentParser(description="Опубликовать учебник для класса")
    parser.add_argument("--grade", type=int, choices=range(1, 12), required=True)
    parser.add_argument("--subject", required=True)
    parser.add_argument("--author", required=True)
    parser.add_argument("--pdf", type=Path, required=True)
    chapter_source = parser.add_mutually_exclusive_group()
    chapter_source.add_argument("--toc-page", type=int)
    chapter_source.add_argument("--chapters", type=Path)
    args = parser.parse_args()

    if not Path(textbook_crud.DB_PATH).is_file():
        parser.error("Запусти команду из папки проекта с lead.db.")

    subject = " ".join(args.subject.split())
    author = " ".join(args.author.split())
    if not subject or not author:
        parser.error("Укажи предмет и автора.")

    try:
        pdf = await prepare_pdf(args.pdf)
        if args.chapters is None:
            chapters = await read_chapters(pdf, args.toc_page)
        else:
            lines = args.chapters.read_text(encoding="utf-8-sig").splitlines()
            chapters = list(dict.fromkeys(line.strip() for line in lines if line.strip()))
            if not chapters:
                raise ValueError("Добавь хотя бы один заголовок главы в файл.")
    except (OSError, ValueError) as error:
        parser.error(str(error))

    book_id = await textbook_crud.add_textbook(
        CATALOG_OWNER,
        {
            "subject": subject,
            "title": f"{subject}. {args.grade} класс",
            "author": author,
            "local_path": str(pdf),
            "status": textbook_crud.STATUS_READY,
        },
    )
    await textbook_crud.add_topics(book_id, chapters)
    await publish_book(args.grade, subject, book_id)
    print(f"{subject} · {author}, {args.grade} класс. Главы: {len(chapters)}.")


if __name__ == "__main__":
    asyncio.run(main())
