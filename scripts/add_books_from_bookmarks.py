"""Добавить книги без готового оглавления: темы из закладок PDF."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import re
import shutil
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import fitz  # noqa: E402

from services.book_to_md import convert  # noqa: E402

BOOKS = [
    (
        "/root/books/_7_klass_peryshkin_i_m__ivanov_a_i_2024.pdf",
        "Физика",
        "Физика. 7 класс",
        "Перышкин И.М., Иванов А.И.",
    ),
    (
        "/root/books/_7_klass_ch_1_korovina_v_ja_2024.pdf",
        "Литература",
        "Литература. 7 класс. Часть 1",
        "Коровина В.Я. и др.",
    ),
    (
        "/root/books/0ec0182c30_literatura_7_klass_ch_2_v_ja_korovina_2024_g_.pdf",
        "Литература",
        "Литература. 7 класс. Часть 2",
        "Коровина В.Я. и др.",
    ),
]


def bookmarks(pdf: Path) -> list[str]:
    titles: list[str] = []
    with fitz.open(pdf) as document:
        for _level, title, _page in document.get_toc(simple=True):
            clean = " ".join(str(title).split())
            if clean and clean not in titles:
                titles.append(clean)
    return titles


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--owner", type=int, default=376212091)
    args = parser.parse_args()
    connection = sqlite3.connect("lead.db")
    for src, subject, title, author in BOOKS:
        pdf_src = Path(src)
        if not pdf_src.exists():
            print("нет файла", src)
            continue
        data = pdf_src.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        folder = Path("/opt/school_helper/storage/books/0") / sha
        folder.mkdir(parents=True, exist_ok=True)
        pdf = folder / "book.pdf"
        if not pdf.exists():
            shutil.copy2(pdf_src, pdf)
        if not (folder / "book.md").exists():
            asyncio.run(convert(pdf, folder, budget_sec=600, max_ocr_pages=20))
        existing = connection.execute(
            "SELECT id FROM textbooks WHERE subject = ? AND title = ? AND user_id = ?",
            (subject, title, 0),
        ).fetchone()
        if existing:
            book_id = existing[0]
            connection.execute(
                "UPDATE textbooks SET local_path = ? WHERE id = ?", (str(pdf), book_id)
            )
        else:
            cursor = connection.execute(
                "INSERT INTO textbooks (user_id, owner_user_id, subject, title, author, local_path, status)"
                " VALUES (0, 0, ?, ?, ?, ?, 'ready')",
                (subject, title, author, str(pdf)),
            )
            book_id = cursor.lastrowid
        topics = bookmarks(pdf)
        connection.execute("DELETE FROM topics WHERE textbook_id = ?", (book_id,))
        for position, topic in enumerate(topics):
            connection.execute(
                "INSERT INTO topics (textbook_id, position, title) VALUES (?, ?, ?)",
                (book_id, position, topic),
            )
        copies = connection.execute(
            "SELECT id FROM textbooks WHERE subject = ? AND owner_user_id = ? AND user_id = ?",
            (subject, args.owner, args.owner),
        ).fetchall()
        if not copies:
            connection.execute(
                "INSERT INTO textbooks (user_id, owner_user_id, subject, title, author, local_path, status)"
                " VALUES (?, ?, ?, ?, ?, ?, 'ready')",
                (args.owner, args.owner, subject, title, author, str(pdf)),
            )
        connection.commit()
        print(f"{subject} · {title}: закладок {len(topics)}")
    connection.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
