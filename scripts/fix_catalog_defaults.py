"""Починить каталог учебников по умолчанию и выдать недостающие книги ученикам.

Что исправляет:
- программа «Литература» должна содержать обе реальные книги каталога
  («Часть 1» и «Часть 2» со статусом ready), а не удалённую книгу;
- в активной программе «История» выбирается полный список тем (не обрезанный);
- для книг с готовым деревом ``toc_nodes`` и пустой таблицей ``topics`` темы
  заполняются из дерева, чтобы работали викторина, контрольная и ассистент;
- ``give_default_books`` выдаёт недостающие учебники уже зарегистрированным ученикам.

Без ``--apply`` только показывает план и ничего не меняет.
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import aiosqlite  # noqa: E402

from db import programs_crud, textbook_crud  # noqa: E402
from services import default_textbooks  # noqa: E402


def find_catalog_parts(subject: str) -> list[tuple[int, str]]:
    with sqlite3.connect(f"file:{ROOT / 'lead.db'}?mode=ro", uri=True) as db:
        return db.execute(
            """
            SELECT b.id, b.title
            FROM textbooks AS b
            WHERE b.user_id = 0 AND b.subject = ? AND b.status = 'ready'
              AND b.title LIKE '%Часть %'
              AND EXISTS (
                  SELECT 1 FROM toc_nodes
                  WHERE textbook_id = b.id AND level = 'section'
              )
            ORDER BY b.id
            """,
            (subject,),
        ).fetchall()


def pick_full_history() -> int | None:
    with sqlite3.connect(f"file:{ROOT / 'lead.db'}?mode=ro", uri=True) as db:
        rows = db.execute(
            """
            SELECT b.id, COUNT(t.id) AS n
            FROM textbooks AS b
            JOIN topics AS t ON t.textbook_id = b.id
            WHERE b.user_id = 0 AND b.subject = 'История' AND b.status = 'ready'
            GROUP BY b.id
            ORDER BY n DESC, b.id
            """
        ).fetchall()
        return int(rows[0][0]) if rows else None


async def backfill_topics_from_tree(db: aiosqlite.Connection, apply: bool) -> list[int]:
    cursor = await db.execute(
        """
        SELECT t.id FROM textbooks AS t
        WHERE (SELECT COUNT(*) FROM topics WHERE textbook_id = t.id) = 0
          AND (SELECT COUNT(*) FROM toc_nodes WHERE textbook_id = t.id AND level = 'section') > 0
        ORDER BY t.id
        """
    )
    book_ids = [int(row[0]) for row in await cursor.fetchall()]
    if apply:
        for book_id in book_ids:
            cursor = await db.execute(
                """
                SELECT number, title FROM toc_nodes
                WHERE textbook_id = ? AND level = 'section'
                ORDER BY parent_id, position, id
                """,
                (book_id,),
            )
            sections = await cursor.fetchall()
            for position, (number, title) in enumerate(sections):
                topic_title = f"§ {number}. {title}" if str(number).strip() else str(title)
                await db.execute(
                    "INSERT INTO topics (textbook_id, position, title) VALUES (?, ?, ?)",
                    (book_id, position, topic_title),
                )
    return book_ids


async def main() -> None:
    parser = argparse.ArgumentParser(description="Починить учебники по умолчанию")
    parser.add_argument("--apply", action="store_true", help="Применить изменения в lead.db")
    args = parser.parse_args()

    textbook_crud.DB_PATH = str(ROOT / "lead.db")
    programs_crud.DB_PATH = str(ROOT / "lead.db")
    default_textbooks.textbook_crud.DB_PATH = str(ROOT / "lead.db")

    lit_parts = find_catalog_parts("Литература")
    history_id = pick_full_history()
    print("Литература (каталожные части с деревом):", lit_parts)
    print("История (самый полный список тем в каталоге): id =", history_id)

    async with aiosqlite.connect(textbook_crud.DB_PATH) as db:
        cursor = await db.execute(
            """
            SELECT pi.id, pi.program_id, pi.title, pi.textbook_id
            FROM program_items AS pi
            JOIN programs AS p ON p.id = pi.program_id
            WHERE p.source = ? AND (
                pi.textbook_id IS NULL
                OR NOT EXISTS (SELECT 1 FROM textbooks AS b WHERE b.id = pi.textbook_id)
            )
            """,
            (default_textbooks.PROGRAM_SOURCE,),
        )
        orphan_items = await cursor.fetchall()
        print("Битые пункты программ (textbook_id не существует):", orphan_items)
        tree_topics = await backfill_topics_from_tree(db, apply=False)
        print("Книги с деревом, но без topics (будут заполнены):", tree_topics)

    if not args.apply:
        print("Проверка без записи. Для применения добавь --apply.")
        return

    async with aiosqlite.connect(textbook_crud.DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        for item_id, _program_id, _title, _textbook_id in orphan_items:
            await db.execute("DELETE FROM program_items WHERE id = ?", (item_id,))
        await db.commit()

    for position, (book_id, _title) in enumerate(lit_parts, start=1):
        for program_row in await _program_ids("Литература"):
            await programs_crud.assign_textbook_to_program(program_row, int(book_id), position=position)

    if history_id is not None:
        for program_row in await _program_ids("История"):
            await programs_crud.assign_textbook_to_program(program_row, history_id, position=0)

    async with aiosqlite.connect(textbook_crud.DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        filled = await backfill_topics_from_tree(db, apply=True)
        await db.commit()
    print("Заполнено topics из дерева для книг:", filled)

    with sqlite3.connect(textbook_crud.DB_PATH) as db:
        user_ids = [
            int(row[0])
            for row in db.execute(
                """
                SELECT DISTINCT user_id FROM textbooks WHERE user_id != 0
                UNION
                SELECT DISTINCT id_tg FROM users WHERE id_tg IS NOT NULL AND id_tg != 0
                ORDER BY 1
                """
            ).fetchall()
        ]
    for user_id in user_ids:
        await default_textbooks.give_default_books(user_id)
    print("Проверено учеников при выдаче учебников:", len(user_ids))


async def _program_ids(subject: str) -> list[int]:
    async with aiosqlite.connect(textbook_crud.DB_PATH) as db:
        cursor = await db.execute(
            "SELECT id FROM programs WHERE source = ? AND status = 'active' AND name LIKE ? ORDER BY id",
            (default_textbooks.PROGRAM_SOURCE, f"{subject}%"),
        )
        return [int(row[0]) for row in await cursor.fetchall()]


if __name__ == "__main__":
    asyncio.run(main())
