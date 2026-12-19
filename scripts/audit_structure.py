"""Проверка: совпадает ли разбор книги с её печатным оглавлением.

Только чтение: ничего не пишет в базу и не меняет файлы. Печатает отчёт по
каждой книге ученика: сколько глав / § в оглавлении, сколько в дереве, вердикт.

Запуск на сервере:
    ./venv/bin/python scripts/audit_structure.py --user 376212091
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.book_structure import _toc_layout  # noqa: E402


def _counts_from_toc(md_path: Path) -> tuple[int, int]:
    lines = [" ".join(line.split()) for line in md_path.read_text(encoding="utf-8").splitlines()]
    chapters, sections = _toc_layout(lines)
    return len(chapters), len(sections)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--user", type=int, required=True)
    args = parser.parse_args()
    connection = sqlite3.connect("file:lead.db?mode=ro", uri=True)
    books = connection.execute(
        "SELECT id, subject, title, local_path FROM textbooks WHERE user_id = ? ORDER BY subject",
        (args.user,),
    ).fetchall()
    print(f"{'предмет':12s} {'глав TOC':>9s} {'глав БД':>8s} {'§ TOC':>6s} {'§ БД':>5s}  вердикт")
    for book_id, subject, title, local_path in books:
        path = Path(local_path)
        md = path.parent / "book.md" if path.is_file() else path / "book.md"
        if not md.exists():
            print(f"{subject:12s} — нет book.md")
            continue
        toc_chapters, toc_sections = _counts_from_toc(md)
        rows = connection.execute(
            "SELECT level, COUNT(*) FROM toc_nodes WHERE textbook_id = ? GROUP BY level",
            (book_id,),
        ).fetchall()
        counts = dict(rows)
        db_chapters = counts.get("chapter", 0)
        db_sections = counts.get("section", 0)
        verdict = "ок"
        if toc_chapters == 0 and toc_sections == 0:
            verdict = "нет оглавления — только список тем"
        elif db_chapters == 0 and db_sections == 0:
            verdict = "дерева нет — список тем"
        elif db_chapters < max(1, toc_chapters * 0.7) or db_sections < max(1, toc_sections * 0.7):
            verdict = "РАЗБОР БЕДНЕЕ ОГЛАВЛЕНИЯ — структуру не показывать"
        print(
            f"{subject:12s} {toc_chapters:9d} {db_chapters:8d} {toc_sections:6d} {db_sections:5d}  {verdict}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
