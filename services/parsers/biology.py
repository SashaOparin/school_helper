"""Отдельный парсер биологии (§-книга с главами, без пунктов).

Разметка: «Глава N. Название» и «§ N. Название» в оглавлении; в теле те же
заголовки плюс колонтитулы «§ N.». Нумерованные вопросы (1. В чём сходство…)
пунктами не являются — это задания внутри §.
"""

from __future__ import annotations

import re

from services.book_structure import (
    BookStructure,
    Chapter,
    Section,
    _toc_layout,
)

_PAGE_RE = re.compile(r"^##\s*Страница\s+(\d+)", re.IGNORECASE)
_SECTION_RE = re.compile(r"^§\s*(\d{1,3})\s*\.?\s*(.*)$")
_CHAPTER_RE = re.compile(r"^(?:Глава|ГЛАВА)\s+(\d{1,3})\s*\.?\s*(.*)$")


def parse_biology(markdown: str) -> BookStructure:
    """Разобрать биологию: главы и § с текстом, без пунктов."""
    lines = [" ".join(line.split()) for line in str(markdown or "").splitlines()]
    toc_start = len(lines)
    for index, line in enumerate(lines):
        if line.lower().startswith("оглавление"):
            toc_start = index
            break
    chapters_toc, sections_toc = _toc_layout(lines)
    book = BookStructure()
    chapter_by_number: dict[str, Chapter] = {}
    for entry in chapters_toc:
        chapter = Chapter(number=entry["number"], title=entry["title"])
        book.chapters.append(chapter)
        chapter_by_number[entry["number"]] = chapter

    current_chapter: Chapter | None = None
    current_section: Section | None = None
    for line in lines[:toc_start]:
        chapter_match = _CHAPTER_RE.match(line)
        if chapter_match:
            number = chapter_match.group(1)
            current_chapter = chapter_by_number.get(number)
            if current_chapter is None:
                current_chapter = Chapter(number=number, title=chapter_match.group(2).strip())
                book.chapters.append(current_chapter)
                chapter_by_number[number] = current_chapter
            current_section = None
            continue
        section_match = _SECTION_RE.match(line)
        if section_match:
            title = section_match.group(2).strip(" .;:-")
            # Колонтитул «§ N.» без названия — не новый параграф.
            if len(title) < 3:
                continue
            current_section = Section(number=int(section_match.group(1)), title=title, body=[])
            if current_chapter is not None:
                current_chapter.sections.append(current_section)
            else:
                book.loose_sections.append(current_section)
            continue
        if current_section is not None:
            current_section.body.append(line)

    if book.loose_sections:
        # § до первой главы (введение) — отдельная глава, чтобы не потерялись.
        intro = Chapter(number="0", title="Введение")
        intro.sections = list(book.loose_sections)
        book.loose_sections.clear()
        book.chapters.insert(0, intro)

    for chapter in book.chapters:
        for section in chapter.sections:
            while section.body and not section.body[0].strip():
                section.body.pop(0)
            while section.body and not section.body[-1].strip():
                section.body.pop()
    return book
