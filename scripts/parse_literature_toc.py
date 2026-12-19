"""Разбор литературы: темы из печатного содержания (произведения и разделы)."""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_DOTS = re.compile(r"(?:\s*\.\s*){3,}")
_TAIL = re.compile(r"^(?P<title>.+?)\s*(?:\s*\.\s*){3,}\s*(?P<page>\d{1,3})\s*$")


def toc_titles(text: str) -> list[str]:
    """Строки содержания: название + точки-заполнители + номер страницы."""
    lines = [" ".join(line.split()) for line in text.splitlines()]
    start = 0
    for index, line in enumerate(lines):
        if line.lower().startswith(("содержание", "оглавление")):
            start = index
            break
    titles: list[str] = []
    pending = ""
    for line in lines[start:]:
        if not line:
            continue
        dots = line.count(" .")
        tail_word = line.rsplit(" ", 1)[-1] if " " in line else ""
        has_page = dots >= 3 and tail_word.isdigit()
        if has_page:
            title = line
            # убрать точки и номер в конце без регулярок с вложенными повторами
            while ". " in title or " ." in title:
                title = title.replace(". ", " ").replace(" .", " ")
            parts = title.split()
            if parts and parts[-1].isdigit():
                parts = parts[:-1]
            title = " ".join(parts).strip(" .")
            title = (pending + " " + title).strip(" .")
            pending = ""
        elif line.isdigit():
            continue
        elif line.isupper() and len(line) > 5:
            titles.append(line.capitalize())
            pending = ""
            continue
        else:
            pending = (pending + " " + line).strip()
            continue
        if 3 < len(title) <= 120:
            titles.append(title)
    unique: list[str] = []
    for title in titles:
        if title not in unique:
            unique.append(title)
    return unique


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--books", nargs="+", type=int, required=True)
    args = parser.parse_args()
    connection = sqlite3.connect("lead.db")
    for book_id in args.books:
        row = connection.execute(
            "SELECT local_path FROM textbooks WHERE id = ?", (book_id,)
        ).fetchone()
        if not row:
            print("нет книги", book_id)
            continue
        path = Path(row[0])
        md = path.parent / "book.md" if path.is_file() else path / "book.md"
        if not md.exists():
            print("нет book.md", book_id)
            continue
        titles = toc_titles(md.read_text(encoding="utf-8"))
        connection.execute("DELETE FROM topics WHERE textbook_id = ?", (book_id,))
        for position, title in enumerate(titles):
            connection.execute(
                "INSERT INTO topics (textbook_id, position, title) VALUES (?, ?, ?)",
                (book_id, position, title),
            )
        connection.commit()
        print(f"книга {book_id}: тем {len(titles)}")
        for title in titles[:8]:
            print("   ", title[:70])
    connection.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
