"""Хранение дерева учебника: глава → параграф → пункт.

Дерево живёт в таблице ``toc_nodes`` рядом с прежней ``topics``: старые темы
остаются рабочими, пока навигация не перейдёт на новую структуру. Каждый узел
хранит свой текст и упражнения, поэтому карточка пункта не зависит от поиска
по заголовкам в MD.

Сборка идёт из MD и не вызывает модель: ``python -m services.toc_store --book N``.
"""

from __future__ import annotations

import argparse
import logging
import re
import sqlite3
from pathlib import Path

from db import textbook_crud
from services.book_structure import BookStructure, parse_structure, parse_via_toc
from services.parsers import pick_parser

logger = logging.getLogger(__name__)

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS toc_nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    textbook_id INTEGER NOT NULL,
    parent_id INTEGER,
    level TEXT NOT NULL,
    number TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    exercises TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL DEFAULT 0,
    page_start INTEGER,
    page_end INTEGER
)
"""

_CREATE_INDEX = (
    "CREATE INDEX IF NOT EXISTS toc_nodes_book ON toc_nodes (textbook_id, level, position)"
)

_CREATE_AUDIT = """
CREATE TABLE IF NOT EXISTS structure_ok (
    textbook_id INTEGER PRIMARY KEY,
    ok INTEGER NOT NULL,
    checked_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""

_CREATE_PROGRESS = """
CREATE TABLE IF NOT EXISTS toc_progress (
    user_id INTEGER NOT NULL,
    node_id INTEGER NOT NULL,
    done_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, node_id)
)
"""


def ensure_tables(connection: sqlite3.Connection) -> None:
    """Создать таблицу дерева и отметки «уже прошёл», если их ещё нет."""
    connection.execute(_CREATE_TABLE)
    connection.execute(_CREATE_INDEX)
    connection.execute(_CREATE_PROGRESS)
    connection.execute(_CREATE_AUDIT)
    # Ранние базы: добавляем колонки со страницами книги.
    columns = {row[1] for row in connection.execute("PRAGMA table_info(toc_nodes)")}
    if "page_start" not in columns:
        connection.execute("ALTER TABLE toc_nodes ADD COLUMN page_start INTEGER")
    if "page_end" not in columns:
        connection.execute("ALTER TABLE toc_nodes ADD COLUMN page_end INTEGER")
    connection.commit()


def mark_done(connection: sqlite3.Connection, user_id: int, node_id: int) -> None:
    """Отметить пункт/параграф пройденным: он уйдёт из списка."""
    ensure_tables(connection)
    connection.execute(
        "INSERT OR REPLACE INTO toc_progress (user_id, node_id) VALUES (?, ?)",
        (int(user_id), int(node_id)),
    )
    connection.commit()


def unmark_done(connection: sqlite3.Connection, user_id: int, node_id: int) -> None:
    """Вернуть пункт в список: снять отметку «уже прошёл»."""
    ensure_tables(connection)
    connection.execute(
        "DELETE FROM toc_progress WHERE user_id = ? AND node_id = ?",
        (int(user_id), int(node_id)),
    )
    connection.commit()


def done_nodes(connection: sqlite3.Connection, user_id: int, textbook_id: int) -> set[int]:
    """Какие узлы книги ученик уже прошёл."""
    ensure_tables(connection)
    rows = connection.execute(
        "SELECT p.node_id FROM toc_progress AS p"
        " JOIN toc_nodes AS n ON n.id = p.node_id"
        " WHERE p.user_id = ? AND n.textbook_id = ?",
        (int(user_id), int(textbook_id)),
    ).fetchall()
    return {int(row[0]) for row in rows}


def save_structure(connection: sqlite3.Connection, textbook_id: int, book: BookStructure) -> dict[str, int]:
    """Перезаписать дерево книги и вернуть счётчики узлов."""
    ensure_tables(connection)
    connection.execute("DELETE FROM toc_nodes WHERE textbook_id = ?", (textbook_id,))
    counts = {"главы": 0, "параграфы": 0, "пункты": 0}

    seen_section_keys: set[tuple[str, str]] = set()
    for chapter_position, chapter in enumerate(book.chapters, start=1):
        chapter_number = str(chapter.number)
        cursor = connection.execute(
            "INSERT INTO toc_nodes (textbook_id, parent_id, level, number, title, position)"
            " VALUES (?, NULL, 'chapter', ?, ?, ?)",
            (textbook_id, chapter_number, chapter.title, chapter_position),
        )
        chapter_id = int(cursor.lastrowid)
        counts["главы"] += 1
        for section_position, section in enumerate(chapter.sections, start=1):
            # Заголовок из одной цифры — колонтитул или строка оглавления.
            if re.fullmatch(r"\d+", section.title.strip()):
                continue
            # Один и тот же § повторяется колонтитулом на каждой странице.
            section_key = (str(section.number), section.title.strip().lower())
            if section_key in seen_section_keys:
                continue
            seen_section_keys.add(section_key)
            cursor = connection.execute(
                "INSERT INTO toc_nodes"
                " (textbook_id, parent_id, level, number, title, body, exercises, position, page_start, page_end)"
                " VALUES (?, ?, 'section', ?, ?, ?, ?, ?, ?, ?)",
                (
                    textbook_id,
                    chapter_id,
                    str(section.number),
                    section.title,
                    section.body_text(),
                    section.exercises_text(),
                    section_position,
                    section.page_start,
                    section.page_end,
                ),
            )
            section_id = int(cursor.lastrowid)
            counts["параграфы"] += 1
            for item_position, item in enumerate(section.items, start=1):
                # Пункт без своего текста — это строка оглавления, а не раздел:
                # такой пропускаем, чтобы не открывать пустую карточку.
                if len(item.theory_text()) + len(item.exercises_text()) < 200:
                    continue
                connection.execute(
                    "INSERT INTO toc_nodes"
                    " (textbook_id, parent_id, level, number, title, body, exercises, position, page_start, page_end)"
                    " VALUES (?, ?, 'item', ?, ?, ?, ?, ?, ?, ?)",
                    (
                        textbook_id,
                        section_id,
                        str(item.number),
                        item.title,
                        item.theory_text(),
                        item.exercises_text(),
                        item_position,
                        getattr(item, "page_start", None),
                        getattr(item, "page_end", None),
                    ),
                )
                counts["пункты"] += 1
            seen_tasks: set[str] = set()
            for task_position, task in enumerate(section.tasks, start=1):
                task_text = "\n".join(task.get("lines") or []).strip()
                if len(task_text) < 40:
                    continue
                task_title = str(task.get("title") or "Задания")
                if task_title in seen_tasks:
                    continue
                seen_tasks.add(task_title)
                connection.execute(
                    "INSERT INTO toc_nodes"
                    " (textbook_id, parent_id, level, number, title, body, position)"
                    " VALUES (?, ?, 'task', ?, ?, ?, ?)",
                    (
                        textbook_id,
                        section_id,
                        str(task_position),
                        str(task.get("title") or "Задания"),
                        task_text,
                        task_position,
                    ),
                )
                counts.setdefault("задания", 0)
                counts["задания"] += 1
    connection.commit()
    # Книги без глав (география): § лежат в loose_sections — сохраняем их
    # на верхнем уровне, иначе дерево пустое.
    for section_position, section in enumerate(book.loose_sections, start=1):
        cursor = connection.execute(
            "INSERT INTO toc_nodes"
            " (textbook_id, parent_id, level, number, title, body, exercises, position, page_start, page_end)"
            " VALUES (?, NULL, 'section', ?, ?, ?, ?, ?, ?, ?)",
            (
                textbook_id,
                str(section.number),
                section.title,
                section.body_text(),
                section.exercises_text(),
                section_position,
                section.page_start,
                section.page_end,
            ),
        )
        counts["параграфы"] += 1
    return counts


def load_tree(connection: sqlite3.Connection, textbook_id: int) -> list[dict]:
    """Вернуть все узлы книги по порядку (главы → параграфы → пункты)."""
    ensure_tables(connection)
    cursor = connection.execute(
        "SELECT id, parent_id, level, number, title, body, exercises, position, page_start, page_end"
        " FROM toc_nodes WHERE textbook_id = ?"
        " ORDER BY level != 'chapter', level != 'section', parent_id, position",
        (textbook_id,),
    )
    columns = [column[0] for column in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def is_usable(connection: sqlite3.Connection, textbook_id: int) -> bool:
    """Годится ли дерево для экранов: достаточно текста и чистые заголовки.

    Разбор без проверки выдаёт «§ 3. Прямоугольные треугольники . 75» и
    пустые параграфы; такую книгу лучше показать старым списком тем.
    """
    rows = connection.execute(
        "SELECT level, title, length(body), length(exercises) FROM toc_nodes"
        " WHERE textbook_id = ? AND level IN ('section', 'item')",
        (int(textbook_id),),
    ).fetchall()
    if not rows:
        return False
    filled = sum(1 for _, _, body, exercises in rows if body + exercises > 80)
    dirty = sum(1 for _, title, _, _ in rows if re.search(r"\d\s*$|\.\s*\d+\s*$", title or ""))
    total = len(rows)
    return filled / total >= 0.5 and dirty / total < 0.3


def build_for_book(textbook_id: int, db_path: str | None = None) -> dict[str, int]:
    """Разобрать MD книги и сохранить дерево. Возвращает счётчики."""
    path = db_path or textbook_crud.DB_PATH
    connection = sqlite3.connect(path)
    try:
        row = connection.execute(
            "SELECT local_path FROM textbooks WHERE id = ?", (textbook_id,)
        ).fetchone()
        if not row:
            raise SystemExit(f"Учебник {textbook_id} не найден")
        md_path = Path(str(row[0])).with_suffix(".md")
        if not md_path.is_file():
            raise SystemExit(f"Нет MD рядом с книгой: {md_path}")
        markdown = md_path.read_text(encoding="utf-8", errors="replace")
        book = pick_parser(markdown)(markdown)
        counts = save_structure(connection, textbook_id, book)
        connection.commit()
        # Вердикт: разбор не должен быть заметно беднее печатного оглавления.
        try:
            from services.book_structure import _toc_layout

            pure = [" ".join(line.split()) for line in markdown.splitlines()]
            toc_chapters, toc_sections = _toc_layout(pure)
            ok = True
            if toc_chapters or toc_sections:
                if counts.get("chapter", 0) < max(1, toc_chapters * 0.7):
                    ok = False
                if counts.get("section", 0) < max(1, toc_sections * 0.7):
                    ok = False
            connection.execute(
                "INSERT OR REPLACE INTO structure_ok (textbook_id, ok) VALUES (?, ?)",
                (int(textbook_id), 1 if ok else 0),
            )
            connection.commit()
        except Exception:
            pass
        try:
            from services.book_pages import (
                align_sections_to_items,
                fix_item_ends,
                link_item_pages,
                link_items_sequential,
                link_toc_pages,
            )

            link_toc_pages(textbook_id)
            link_item_pages(textbook_id)
            link_items_sequential(textbook_id)
            fix_item_ends(textbook_id)
            align_sections_to_items(textbook_id)
        except Exception:
            logging.getLogger(__name__).info(
                "Страницы книги %s не привязаны", textbook_id, exc_info=True
            )
        return counts
    finally:
        connection.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Собрать дерево учебника из MD")
    parser.add_argument("--book", type=int, required=True, help="ID учебника в базе")
    arguments = parser.parse_args()
    counts = build_for_book(arguments.book)
    print("сохранено:", counts)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
