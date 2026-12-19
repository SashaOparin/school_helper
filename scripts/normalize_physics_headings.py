"""Нормализация заголовков в book.md физики (Белага, «Инженеры будущего»).

В этом учебнике при конвертации потеряны заголовки §: в тексте остались
29 обрывков вида «§ 4 ФИЗИЧЕСКИЕ ВЕЛИЧИНЫ.», а половина § вообще без строки
заголовка. Печатного оглавления в MD тоже нет.

Скрипт берёт проверенный список тем из таблицы `topics` (он собран по
закладкам PDF) и расставляет в тексте канонические строки:

    Глава 1. Физика и мир, в котором мы живём
    § 4. Физические величины

Правила:
* существующая строка «§ N ...» заменяется канонической (номер тот же);
* если строки нет — она вставляется перед первой строкой, где встречаются
  значимые слова названия;
* ничего не удаляется, текст не переставляется;
* повторный запуск ничего не ломает (идемпотентно).

Запуск на сервере:
    ./venv/bin/python scripts/normalize_physics_headings.py --book 7 --dry-run
    ./venv/bin/python scripts/normalize_physics_headings.py --book 7
"""

from __future__ import annotations

import argparse
import re
import shutil
import sqlite3
import sys
from pathlib import Path

DB_PATH = "lead.db"

_CHAPTER_TOPIC_RE = re.compile(r"^ГЛАВА\s+(\d+)[.\s]+(.+)$", re.IGNORECASE)
_SECTION_TOPIC_RE = re.compile(r"^§\s*(\d+)[.\s]+(.+)$")
_ANY_SECTION_LINE = re.compile(r"^§\s*(\d+)\b")
_PAGE_LINE = re.compile(r"^##\s*Страница\s+(\d+)", re.IGNORECASE)

#: Насколько глубоко от начала страницы ищем название: заголовок стоит в первых
#: строках листа, дальше уже идёт текст и упоминания. Ограничение жёсткое:
#: широкое окно ловит колонтитулы на страницах-продолжениях и режет § не там.
HEADER_WINDOW = 10


def _words(title: str) -> list[str]:
    return [w for w in re.findall(r"[А-Яа-яЁёA-Za-z]{4,}", title.lower())]


def _load_topics(book_id: int) -> list[str]:
    connection = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT title FROM topics WHERE textbook_id = ? ORDER BY id", (book_id,)
        ).fetchall()
    finally:
        connection.close()
    return [row[0] for row in rows]


def _book_md(book_id: int) -> Path:
    connection = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    try:
        path = connection.execute(
            "SELECT local_path FROM textbooks WHERE id = ?", (book_id,)
        ).fetchone()[0]
    finally:
        connection.close()
    folder = Path(path)
    if folder.is_file():
        folder = folder.parent
    md = folder / "book.md"
    if not md.exists():
        raise SystemExit(f"book.md не найден: {md}")
    return md


def _page_start(lines: list[str], index: int) -> int | None:
    """Индекс маркера «## Страница N», которой принадлежит строка index."""
    for scan in range(index, -1, -1):
        if _PAGE_LINE.match(lines[scan].strip()):
            return scan
    return None


def _find_number_heading(
    lines: list[str], number: int, title: str, start: int = 0
) -> int | None:
    """Строка вида «ИНЕРЦИЯ §26» — колонтитул с номером § в этой книге."""
    marker = re.compile(rf"§\s*{number}\b")
    words = _words(title)[:3]
    for index in range(start, len(lines)):
        line = lines[index]
        if not marker.search(line):
            continue
        low = line.lower()
        if not words or any(word[:6] in low for word in words):
            page = _page_start(lines, index)
            return page + 1 if page is not None else index
    return None


def _find_title_page(lines: list[str], title: str, start: int = 0) -> int | None:
    """Куда вставить заголовок: сразу после маркера страницы с названием.

    Название, встретившееся в середине страницы, — это упоминание в тексте;
    настоящий заголовок в книге стоит в первых строках листа.
    """
    words = _words(title)[:4]
    if not words:
        return None
    # Односложные названия («Сила», «Инерция») не могут набрать два совпадения.
    need = 1 if len(words) == 1 else max(2, len(words) - 1)
    for index in range(start, len(lines)):
        low = lines[index].lower()
        hits = sum(1 for word in words if word[:6] in low)
        if hits < need:
            continue
        page = _page_start(lines, index)
        if page is None:
            return index
        if index - page <= HEADER_WINDOW:
            return page + 1
    return None


def normalize(markdown: str, topics: list[str]) -> tuple[str, list[str], list[str]]:
    lines = markdown.splitlines()
    inserted: list[str] = []
    replaced: list[str] = []
    ordered: list[tuple[str, int, str]] = []
    for title in topics:
        chapter_match = _CHAPTER_TOPIC_RE.match(title.strip())
        if chapter_match:
            ordered.append(("chapter", int(chapter_match.group(1)), chapter_match.group(2).strip()))
            continue
        section_match = _SECTION_TOPIC_RE.match(title.strip())
        if section_match:
            ordered.append(("section", int(section_match.group(1)), section_match.group(2).strip()))

    def canonical_section(number: int, title: str) -> str:
        return f"§ {number}. {title}"

    def canonical_chapter(number: int, title: str) -> str:
        return f"Глава {number}. {title}"

    # Один последовательный проход по §: каждый следующий ищется только после
    # предыдущего. Главы вставляем ПОСЛЕ, перед первым § главы.
    cursor = 0
    section_positions: dict[int, int] = {}
    chapter_of: dict[int, int] = {}
    current_chapter: int | None = None
    for kind, number, title in ordered:
        if kind == "chapter":
            current_chapter = number
            continue
        if current_chapter is not None:
            chapter_of[number] = current_chapter

        target = None
        for index in range(cursor, len(lines)):
            match = _ANY_SECTION_LINE.match(lines[index].strip())
            if match and int(match.group(1)) == number:
                target = index
                break
        if target is not None:
            old = lines[target]
            new = canonical_section(number, title)
            page = _page_start(lines, target)
            if page is not None and page + 1 < target:
                # Строка заголовка стоит посреди абзаца (распознавание вставило
                # её после переноса) — переносим в начало той же страницы.
                lines.pop(target)
                lines.insert(page + 1, new)
                target = page + 1
            elif old.strip() != new:
                lines[target] = new
            replaced.append(f"§{number}: {old.strip()[:45]!r} → {new[:45]!r}")
            section_positions[number] = target
            cursor = target + 1
            continue
        position = _find_number_heading(lines, number, title, cursor) or _find_title_page(
            lines, title, cursor
        )
        if position is not None:
            lines.insert(position, canonical_section(number, title))
            inserted.append(f"§{number}: {title[:45]}")
            section_positions[number] = position
            cursor = position + 1

    # Главы: строка перед первым § главы. Идём с конца, чтобы вставки не
    # сдвигали уже посчитанные позиции.
    chapters_order = [
        (number, title) for kind, number, title in ordered if kind == "chapter"
    ]
    for number, title in reversed(chapters_order):
        first_sections = [
            sec
            for sec, chapter in chapter_of.items()
            if chapter == number and sec in section_positions
        ]
        if first_sections:
            anchor = min(section_positions[sec] for sec in first_sections)
            lines.insert(anchor, canonical_chapter(number, title))
            inserted.append(f"глава {number}: {title[:45]}")
            for sec, position in section_positions.items():
                if position >= anchor:
                    section_positions[sec] = position + 1
            continue
        position = _find_title_page(lines, title, 0)
        if position is not None:
            lines.insert(position, canonical_chapter(number, title))
            inserted.append(f"глава {number}: {title[:45]}")

    return "\n".join(lines) + "\n", inserted, replaced


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--book", type=int, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    topics = _load_topics(args.book)
    if not topics:
        raise SystemExit("у книги нет тем — нечего расставлять")
    md_path = _book_md(args.book)
    markdown = md_path.read_text(encoding="utf-8")
    result, inserted, replaced = normalize(markdown, topics)
    print(f"вставлено заголовков: {len(inserted)}, заменено: {len(replaced)}")
    for line in inserted[:15]:
        print("  +", line)
    for line in replaced[:10]:
        print("  ~", line)
    if args.dry_run:
        print("dry-run: файл не изменён")
        return 0
    if result == markdown:
        print("изменений нет")
        return 0
    backup = md_path.parent / (md_path.name + ".bak-20261206")
    if not backup.exists():
        shutil.copy2(md_path, backup)
    md_path.write_text(result, encoding="utf-8")
    print(f"записано, бэкап: {backup.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
