"""Парсер литературы: разделы и произведения из печатного содержания.

В книгах Коровиной нет «§», есть содержание с точками-заполнителями:
раздел капсом («ДРЕВНЕРУССКАЯ ЛИТЕРАТУРА»), ниже произведения с номером
страницы. Строим главы = разделы, § = произведения, страницы — из содержания.
"""

from __future__ import annotations

import re

from services.book_structure import BookStructure, Chapter, Section

_PAGE_RE = re.compile(r"^##\s*Страница\s+(\d+)", re.IGNORECASE)


def _clean(line: str) -> str:
    title = line
    while ".." in title:
        title = title.replace("..", ".")
    while ". " in title or " ." in title:
        title = title.replace(". ", " ").replace(" .", " ")
    return " ".join(title.split()).strip(" .")


def _toc_entries(text: str) -> list[tuple[str, int, bool]]:
    """(название, страница, это_раздел) из содержания, по порядку."""
    lines = [" ".join(line.split()) for line in text.splitlines()]
    start = None
    for index, line in enumerate(lines):
        if line.lower().startswith(("содержание", "оглавление")):
            start = index
            break
    if start is None:
        return []
    entries: list[tuple[str, int, bool]] = []
    pending = ""
    awaiting = ""
    for line in lines[start + 1 :]:
        if not line:
            continue
        tail = line.rsplit(" ", 1)[-1] if " " in line else ""
        if line.isdigit() and awaiting:
            entries.append((awaiting, int(line), False))
            awaiting = ""
            continue
        if line.count(" .") >= 3 and not tail.isdigit():
            # Название перенесено на следующую строку — склеиваем с началом.
            awaiting = f"{pending} {_clean(line)}".strip() if pending else _clean(line)
            pending = ""
            continue
        if line.count(" .") >= 3 and tail.isdigit():
            title = _clean(line)
            parts = title.split()
            if parts and parts[-1].isdigit():
                parts = parts[:-1]
            title = " ".join(parts)
            if pending:
                title = f"{pending} {title}"
                pending = ""
            if title:
                entries.append((title, int(tail), False))
            continue
        if line.isdigit():
            continue
        if line.isupper() and len(line) > 5:
            entries.append((line.capitalize(), 0, True))
            pending = ""
            continue
        pending = f"{pending} {line}".strip()
    return entries


def parse_literature(markdown: str) -> BookStructure:
    """Собрать разделы и произведения, привязав их к страницам книги."""
    text = str(markdown or "")
    lines = [" ".join(line.split()) for line in text.splitlines()]
    page_starts: list[tuple[int, int]] = []
    page = None
    for index, line in enumerate(lines):
        match = _PAGE_RE.match(line)
        if match:
            page = int(match.group(1))
            page_starts.append((index, page))
    if not page_starts:
        return BookStructure()

    entries = _toc_entries(text)
    if not entries:
        return BookStructure()

    # Смещение печатной страницы к странице MD: ищем в теле, НЕ в содержании.
    toc_start = len(lines)
    for index, line in enumerate(lines):
        if line.lower().startswith(("содержание", "оглавление")):
            toc_start = index
            break
    offset = 0
    for title, printed, is_section in entries:
        if is_section or not printed:
            continue
        needle = title.lower()[:30]
        for index, line in enumerate(lines[:toc_start]):
            if needle and needle in line.lower():
                current = None
                for start_index, start_page in page_starts:
                    if start_index <= index:
                        current = start_page
                    else:
                        break
                if current is not None:
                    offset = current - printed
                break
        break

    book = BookStructure()
    chapter: Chapter | None = None
    sections: list[tuple[Section, int]] = []
    for title, printed, is_section in entries:
        if is_section:
            chapter = Chapter(number=str(len(book.chapters) + 1), title=title)
            book.chapters.append(chapter)
            continue
        if not title or len(title) < 3:
            continue
        start = max(1, printed + offset) if printed else 1
        section = Section(number=len(sections) + 1, title=title, body=[])
        if chapter is None:
            chapter = Chapter(number="1", title="Литература")
            book.chapters.append(chapter)
        chapter.sections.append(section)
        sections.append((section, start))

    ordered = sorted(sections, key=lambda pair: pair[1])
    for position, (section, start) in enumerate(ordered):
        end = ordered[position + 1][1] - 1 if position + 1 < len(ordered) else start
        section.page_start = start
        section.page_end = max(start, end)
        section.body = _slice_pages(lines, page_starts, start, section.page_end)
    return book


def _slice_pages(
    lines: list[str], page_starts: list[tuple[int, int]], first: int, last: int
) -> list[str]:
    """Текст между маркерами страниц first..last."""
    bounds = {page: index for index, page in page_starts}
    if first not in bounds:
        return []
    start_index = bounds[first]
    end_index = len(lines)
    for page in range(last + 1, last + 5):
        if page in bounds:
            end_index = bounds[page]
            break
    return lines[start_index:end_index]
