"""Отдельный парсер геометрии (Атанасян и подобные книги).

Своя разметка: главы и § в оглавлении, внутри § — теория, затем блоки
«Практические задания», «Задачи», «Вопросы для повторения», а пункты в тексте
идут без отдельной нумерации заголовков. Универсальный парсер на такой книге
рвёт текст, поэтому здесь своя логика.

Возвращает то же дерево ``BookStructure``, что и остальные парсеры: интерфейс
бота не зависит от того, каким парсером собрана книга.
"""

from __future__ import annotations

import logging
import re

from services.book_structure import (
    BookStructure,
    Chapter,
    Item,
    Section,
    _clean_title,
    _EXERCISE_RE,
    _EXERCISE_START,
    _ITEM_RE,
    _looks_like_title,
    _SECTION_RE,
    _strip_leaders,
    _titles_match,
    _toc_layout,
)

logger = logging.getLogger(__name__)

_TASK_TITLES = (
    "практические задания",
    "задачи",
    "вопросы для повторения",
    "дополнительные задачи",
)


def _norm(line: str) -> str:
    return " ".join(str(line or "").split())


_BARE_HEADER_RE = re.compile(r"^§\s*(\d+)$")
_DOTTED_HEADER_RE = re.compile(r"^§\s*(\d+)\.\s*\S")


def _heading_candidates(lines: list[str]) -> list[tuple[int, int, bool]]:
    """Все строки-заголовки § в теле: «§ 4. Название» и колонтитулы «§4».

    Возвращает (номер строки, номер §, это_колонтитул). Колонтитул, идущий
    сразу после настоящего заголовка того же §, отбрасываем — это повтор.
    """
    candidates: list[tuple[int, int, bool]] = []
    for index, line in enumerate(lines):
        text = _norm(line)
        bare = _BARE_HEADER_RE.match(text)
        if bare:
            candidates.append((index, int(bare.group(1)), True))
            continue
        dotted = _DOTTED_HEADER_RE.match(text)
        if dotted:
            candidates.append((index, int(dotted.group(1)), False))
    result: list[tuple[int, int, bool]] = []
    for index, number, is_bare in candidates:
        if (
            is_bare
            and result
            and result[-1][2] is False
            and result[-1][1] == number
            and index - result[-1][0] < 150
        ):
            continue
        result.append((index, number, is_bare))
    return result


def _find_section_lines(lines: list[str], toc_sections: list[dict]) -> list[tuple[int, dict]]:
    """Найти в теле книги начало каждого § из оглавления, по порядку.

    Идём по оглавлению и по списку заголовков тела одновременно: для каждого §
    берём первый подходящий по номеру заголовок после предыдущего. Если своего
    заголовка у § нет вообще, он не получает своей границы и его текст
    остаётся в предыдущем § — так ошибка одного параграфа не съедает главы.
    """
    candidates = _heading_candidates(lines)
    found: list[tuple[int, dict]] = []
    pointer = 0
    for section in toc_sections:
        number = int(section["number"])
        scan = pointer
        while scan < len(candidates) and candidates[scan][1] != number:
            scan += 1
        if scan < len(candidates):
            found.append((candidates[scan][0], section))
            pointer = scan + 1
    return found


def _split_tasks(lines: list[str]) -> tuple[list[str], list[dict]]:
    """Разделить текст § на теорию и блоки заданий."""
    theory: list[str] = []
    tasks: list[dict] = []
    current: dict | None = None
    for line in lines:
        text = _norm(line)
        if _EXERCISE_RE.match(text):
            marker = _clean_title(text)
            current = {"title": marker, "lines": []}
            tasks.append(current)
            continue
        if current is not None:
            current["lines"].append(line)
        else:
            theory.append(line)
    return theory, tasks


def _split_items(theory: list[str], toc_items: list[tuple[int, str]], section_title: str = "") -> tuple[list[str], list[Item]]:
    """Отрезать в теории пункты по их заголовкам из оглавления.

    В геометрии пункт в тексте идёт как «1 Точки, прямые, отрезки» — номер без
    точки, поэтому проверяем оба варианта записи.
    """
    marks: list[tuple[int, int, str]] = []
    for number, title in toc_items:
        words = [word for word in re.findall(r"[А-Яа-яЁёA-Za-z]{4,}", title.lower())]
        first_word = words[0] if words else ""
        for index, line in enumerate(theory):
            text = _norm(line)
            if text.startswith(f"{number}."):
                rest = text[len(f"{number}.") :].strip().lower()
            elif text.startswith(f"{number} "):
                rest = text[len(f"{number} ") :].strip().lower()
            else:
                continue
            if first_word and first_word[:6] not in rest:
                continue
            marks.append((index, number, title))
            break
    # В оглавлении не у всех пунктов есть номер (строка без страницы),
    # поэтому добираем заголовки прямо из текста: «N. Название».
    known = {number for _index, number, _title in marks}
    for index, line in enumerate(theory):
        text = _norm(line)
        match = re.match(r"^(\d{1,3})\.\s+(.+)$", text)
        if not match:
            continue
        number = int(match.group(1))
        title = match.group(2).strip()
        if number in known:
            continue
        if _EXERCISE_START.match(title):
            continue
        # Заголовок стоит отдельной строкой после пустой строки или маркера
        # страницы; «20. Если многоугольник…» — это перенос строки текста.
        previous = theory[index - 1].strip() if index > 0 else ""
        if previous and not previous.startswith("## Страница"):
            if previous.lower() != (section_title or "").strip().lower():
                continue
        if len(title) > 60 or title.endswith((",", ":", ";", "—", "-")):
            continue
        marks.append((index, number, title))
        known.add(number)
    marks.sort(key=lambda entry: entry[0])
    if not marks:
        return theory, []
    intro = theory[: marks[0][0]]
    items: list[Item] = []
    for position, (start, number, title) in enumerate(marks):
        end = marks[position + 1][0] if position + 1 < len(marks) else len(theory)
        chunk = theory[start:end]
        text = "\n".join(chunk[1:]).strip() if len(chunk) > 1 else ""
        items.append(Item(number=number, title=title, theory=[text]))
    return intro, items


def parse_geometry(markdown: str) -> BookStructure:
    """Разобрать книгу с геометрической разметкой."""
    lines = [_norm(line) for line in str(markdown or "").splitlines()]
    toc_start = None
    for index, line in enumerate(lines):
        if line.strip().lower().startswith("оглавление"):
            toc_start = index
            break
    if toc_start is None:
        return BookStructure()
    body = lines[:toc_start]
    chapter_entries, toc_sections = _toc_layout(lines)
    if not chapter_entries or not toc_sections:
        return BookStructure()

    book = BookStructure()
    chapter_by_number: dict[str, Chapter] = {}
    for entry in chapter_entries:
        chapter = Chapter(number=entry["number"], title=entry["title"])
        book.chapters.append(chapter)
        chapter_by_number[entry["number"]] = chapter

    starts = _find_section_lines(body, toc_sections)
    # Заголовок § в файле иногда стоит ПОСЛЕ первого пункта: подтягиваем
    # начало § назад, к строке с его названием, иначе первый пункт теряется.
    adjusted: list[tuple[int, dict]] = []
    lower = 0
    for position, (start, toc_section) in enumerate(starts):
        title = str(toc_section.get("title") or "").strip().lower()
        best = start
        if title:
            for index in range(start, max(lower, start - 300), -1):
                if body[index].strip().lower() == title:
                    best = index
                    break
        adjusted.append((best, toc_section))
        lower = start + 1
    starts = adjusted
    for position, (start, toc_section) in enumerate(starts):
        end = starts[position + 1][0] if position + 1 < len(starts) else len(body)
        chunk = body[start:end]
        theory, tasks = _split_tasks(chunk)
        intro, items = _split_items(theory, toc_section.get("items", []), str(toc_section.get("title") or ""))
        section = Section(
            number=int(toc_section["number"]),
            title=str(toc_section["title"]),
            body=intro,
            items=items,
        )
        section.tasks = tasks
        chapter = chapter_by_number.get(toc_section.get("chapter") or "")
        if chapter is None and book.chapters:
            chapter = book.chapters[0]
        if chapter is not None:
            chapter.sections.append(section)

    for chapter in book.chapters:
        chapter.sections.sort(key=lambda entry: entry.number)
    return book
