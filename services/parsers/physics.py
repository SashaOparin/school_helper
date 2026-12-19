"""Отдельный парсер физики (Белага, «Инженеры будущего», 7 класс).

Особенность книги: при конвертации в MD её печатное оглавление и большая часть
заголовков § потерялись. Скрипт `scripts/normalize_physics_headings.py`
расставляет в тексте канонические строки:

    Глава 1. Физика и мир, в котором мы живём
    § 4. Физические величины

Поэтому разбор здесь простой и предсказуемый: режем текст по этим строкам,
без эвристик универсального парсера. Возвращаем то же дерево `BookStructure`.
"""

from __future__ import annotations

import re

from services.book_structure import BookStructure, Chapter, Section

_CHAPTER_LINE = re.compile(r"^Глава\s+(\d+)\s*\.\s*(.+)$")
_SECTION_LINE = re.compile(r"^§\s*(\d+)\s*\.\s*(.+)$")
_PAGE_NUMBER_RE = re.compile(r"^\d{1,3}$")
_RUNNING_HEADER_RE = re.compile(r"^(?:\d{1,3}\s+)?ГЛАВА\s+\d+", re.IGNORECASE)


def _title_case(raw: str) -> str:
    """«ФИЗИКА И МИР» → «Физика и мир»: убираем капс из распознавания."""
    text = " ".join(str(raw or "").split())
    if not text:
        return ""
    if text.upper() == text:
        return text[:1].upper() + text[1:].lower()
    return text


def parse_physics(markdown: str) -> BookStructure:
    """Разобрать физику по каноническим заголовкам глав и §."""
    lines = [" ".join(line.split()) for line in str(markdown or "").splitlines()]
    book = BookStructure()
    chapter: Chapter | None = None
    section: Section | None = None

    for line in lines:
        chapter_match = _CHAPTER_LINE.match(line)
        if chapter_match:
            number = chapter_match.group(1)
            title = _title_case(chapter_match.group(2))
            if chapter is not None and chapter.number == number and not chapter.title:
                # § до первого «Глава N» уже собраны в заготовку — даём ей имя.
                chapter.title = title
                continue
            chapter = Chapter(number=number, title=title)
            book.chapters.append(chapter)
            section = None
            continue
        section_match = _SECTION_LINE.match(line)
        if section_match:
            if chapter is None:
                chapter = Chapter(number="1", title="")
                book.chapters.append(chapter)
            section = Section(
                number=int(section_match.group(1)),
                title=_title_case(section_match.group(2)),
                body=[],
            )
            chapter.sections.append(section)
            continue
        if section is not None:
            if line.startswith("## Страница"):
                continue
            # Колонтитулы вида «7 ГЛАВА 1. Физика и мир…» и голые номера страниц
            # попадают в текст при распознавании — в главе они лишние.
            if _PAGE_NUMBER_RE.match(line) or _RUNNING_HEADER_RE.match(line):
                continue
            section.body.append(line)

    for chapter in book.chapters:
        for section in chapter.sections:
            # Хвост раздела: пустые строки и мусорные колонтитулы.
            while section.body and not section.body[0].strip():
                section.body.pop(0)
            while section.body and not section.body[-1].strip():
                section.body.pop()
    return book
