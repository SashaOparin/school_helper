"""Универсальный разбор структуры учебника: глава → параграф → пункт.

Правила не привязаны к конкретной книге и опираются только на разметку текста:

* **глава** — строка «Глава 12. Название», «ГЛАВА IV. НАЗВАНИЕ» (римские или
  арабские цифры). Повторяющиеся колонтитулы («Глава II Функции» на каждой
  странице) не создают новую главу: имя сравнивается с текущим;
* **параграф** — «§ 4. Функции и их графики» или «§ 4 ФУНКЦИИ И ИХ ГРАФИКИ»;
* **пункт** — «11. Числовые промежутки» со сквозной нумерацией: номер обязан
  быть следующим ожидаемым, иначе это не заголовок, а упражнение;
* **упражнения** — блок «Упражнения» после теории пункта (или
  «Дополнительные упражнения к главе»). Всё, что идёт после маркера до
  следующего пункта, считается заданиями.

Разбор только читает текст: он не ходит в модель и не меняет базу.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Кириллические двойники латинских римских цифр: «Глава Х» в оглавлениях
# нередко набрана русской буквой Х.
_ROMAN_LOOKALIKES = str.maketrans({"Х": "X", "х": "x", "І": "I", "Ѵ": "V", "С": "C"})
_CHAPTER_RE = re.compile(r"^(?:ГЛАВА|Глава)\s*([IVXLCDMХІѴС]+|\d{1,2})\b\s*\.?\s*(.{0,200})$")


def _roman(token: str) -> str:
    """Привести номер главы к латинским римским цифрам."""
    return str(token or "").translate(_ROMAN_LOOKALIKES).upper()
_SECTION_RE = re.compile(r"^§\s*(\d{1,3})\s*\.?\s*(.{2,200})$")
_ITEM_RE = re.compile(r"^(\d{1,3})\.\s*([А-ЯЁA-Z][^\n]{2,90})$")
_EXERCISE_RE = re.compile(
    r"^(Упражнения|Задания|Задачи|Практические\s+задания|Вопросы\s+и\s+задания|"
    r"Вопросы\s+для\s+повторения.*|"
    r"Дополнительные\s+упражнения.*|Дополнительные\s+задачи.*|Контрольные\s+вопросы.*)$",
    re.IGNORECASE,
)

#: Слова, с которых начинаются задания, а не заголовки пунктов.
_EXERCISE_START = re.compile(
    r"^(Найдите|Вычислите|Решите|Докажите|Постройте|Сравните|Запишите|"
    r"Выразите|Упростите|Представьте|Разложите|Преобразуйте|Определите|"
    r"Принадлежат|Является|Имеет|Какие|Какое|Какой|Сколько|Может|Верно|"
    r"Изобразите|Отметьте|Задайте|Составьте|Проведите|Пользуясь|Используя)"
)


def _clean_title(text: str) -> str:
    """Убрать точки-заполнители, номер страницы и лишние пробелы."""
    title = " ".join(str(text or "").replace(". . .", " ").split())
    # Хвост «. 75» или « 75» — номер страницы из колонтитула/оглавления.
    title = re.sub(r"(?:\s*\.)+\s*\d{1,4}\s*$", "", title)
    title = re.sub(r"\s+\d{1,4}\s*$", "", title)
    title = title.strip(" .:;—-")
    if title.isupper():
        title = title.capitalize()
    return title


def _toc_layout(lines: list[str]) -> tuple[list[dict], list[dict]]:
    """Главы и параграфы из печатного оглавления, с номерами пунктов."""
    start = None
    for index, line in enumerate(lines):
        stripped = line.strip().lower().rstrip(" .:;—-")
        if stripped.startswith("оглавление") or stripped == "содержание":
            start = index
            break
    if start is None:
        # Оглавления нет: считать весь файл оглавлением нельзя — случайные
        # «Глава»/«§» из тела перестроят всё дерево.
        return [], []
    region = lines[start:]
    chapters: list[dict] = []
    sections: list[dict] = []
    chapter_number: str | None = None
    current: dict | None = None
    for index, line in enumerate(region):
        match = _CHAPTER_RE.match(line)
        if match:
            number = _roman(match.group(1))
            title = _clean_title(match.group(2))
            if not title:
                for follow in region[index + 1 : index + 3]:
                    candidate = _strip_leaders(follow)
                    if _looks_like_title(candidate):
                        title = candidate
                        break
            if title and not any(item["number"] == number for item in chapters):
                chapters.append({"number": number, "title": title})
                chapter_number = number
                current = None
            continue
        match = _SECTION_RE.match(line)
        if match:
            title = _strip_leaders(match.group(2))
            if not title:
                continue
            current = {
                "chapter": chapter_number,
                "number": int(match.group(1)),
                "title": title,
                "items": [],
            }
            sections.append(current)
            continue
        match = _ITEM_RE.match(line)
        if match and current is not None:
            current["items"].append((int(match.group(1)), _strip_leaders(match.group(2))))
    return chapters, sections



def _split_items_from_body(body_lines: list[str], toc_items: list[tuple[int, str]]) -> list[Item]:
    """Нарезать текст параграфа по заголовкам пунктов из оглавления."""
    if not body_lines or not toc_items:
        return []
    marks: list[tuple[int, int, str]] = []
    for index, line in enumerate(body_lines):
        stripped = line.strip()
        for number, title in toc_items:
            prefix = f'{number}.'
            if not stripped.startswith(prefix):
                continue
            rest = stripped[len(prefix):].strip().lower()
            words = title.lower().split()
            if words and words[0][:6] in rest:
                marks.append((index, number, title))
                break
    result: list[Item] = []
    for position, (start_at, number, title) in enumerate(marks):
        end_at = marks[position + 1][0] if position + 1 < len(marks) else len(body_lines)
        chunk_lines = body_lines[start_at:end_at]
        chunk = (chr(10).join(chunk_lines)).strip()
        first, _, tail = chunk.partition(chr(10))
        result.append(Item(number=number, title=title, theory=[tail.strip() or chunk]))
    return result


def reassign_by_toc(book: BookStructure, lines: list[str]) -> BookStructure:
    """Переставить пункты в их главы и § строго по печатному оглавлению."""
    chapters, sections = _toc_layout(lines)
    if len(chapters) < 2 or len(sections) < 3:
        return book
    items_by_number: dict[int, Item] = {item.number: item for item in book.items}
    parsed_sections = book.sections
    result = BookStructure()
    chapter_by_number: dict[str, Chapter] = {}
    for entry in chapters:
        chapter = Chapter(number=entry["number"], title=entry["title"])
        result.chapters.append(chapter)
        chapter_by_number[entry["number"]] = chapter

    for entry in sections:
        chapter = chapter_by_number.get(entry["chapter"])
        if chapter is None:
            continue
        section = Section(number=entry["number"], title=entry["title"])
        for number, title in entry.get("items", []):
            item = items_by_number.get(number)
            if item is None:
                continue
            # Пункт из тела книги подходит, только если совпадает название:
            # иначе это строка упражнения, а не заголовок.
            words = {word for word in re.findall(r"[А-Яа-яЁёA-Za-z]{4,}", title.lower())}
            own = {word for word in re.findall(r"[А-Яа-яЁёA-Za-z]{4,}", item.title.lower())}
            if words and own and len(words & own) / min(len(words), len(own)) < 0.5:
                continue
            section.items.append(item)
        def toc_share(candidate: Section) -> float:
            lines = [line for line in candidate.body if line.strip()]
            if not lines:
                return 1.0
            dots = sum(1 for line in lines if " . . ." in line or line.strip().isdigit())
            return dots / len(lines)

        candidates = [
            parsed
            for parsed in parsed_sections
            if _titles_match(parsed.title, section.title)
            or (parsed.number == section.number and parsed.body)
        ]
        candidates = [candidate for candidate in candidates if len(candidate.body) > 50]
        matched = min(candidates, key=toc_share) if candidates else None
        if matched is not None:
            section.body = matched.body
            section.exercises = matched.exercises
            section.tasks = matched.tasks
        if entry.get("items") and section.body:
            # Текст параграфа важнее случайных «пунктов» из упражнений.
            split = _split_items_from_body(section.body, entry["items"])
            if split:
                section.items = split
        chapter.sections.append(section)
    return result


def _strip_leaders(line: str) -> str:
    """Название из строки оглавления: отрезать точки-заполнители и номер страницы."""
    text = re.split(r"(?:\s\.){3,}|\s*\.{3,}", str(line or ""))[0]
    text = re.sub(r"\s+\d+\s*$", "", text.strip())
    return _clean_title(text)


def _looks_like_title(text: str) -> bool:
    """Похоже ли на название главы, а не на строку ответов или повтор заголовка."""
    if not 3 <= len(text) <= 70:
        return False
    lowered = text.lower()
    if lowered.startswith(("глава", "оглавление", "страница", "§")) or lowered == "глава":
        return False
    if any(symbol in text for symbol in ("=", ";", "{", "}", "|")):
        return False
    if text[:1].isdigit():
        return False
    letters = len(re.findall(r"[А-Яа-яЁёA-Za-z]", text))
    digits = len(re.findall(r"\d", text))
    return letters >= 3 and letters >= digits * 2


def _toc_chapter_titles(lines: list[str]) -> dict[str, str]:
    """Названия глав из печатного оглавления: «Глава I» и строка ниже."""
    titles: dict[str, str] = {}
    start = None
    for index, line in enumerate(lines):
        stripped = line.strip().lower().rstrip(" .:;—-")
        if stripped.startswith("оглавление") or stripped == "содержание":
            start = index
            break
    if start is None:
        return {}
    region = lines[start:]
    for index, line in enumerate(region):
        match = _CHAPTER_RE.match(line)
        if not match:
            continue
        number = _roman(match.group(1))
        title = _clean_title(match.group(2))
        if not title:
            for follow in region[index + 1 : index + 3]:
                candidate = _strip_leaders(follow)
                if _looks_like_title(candidate):
                    title = candidate
                    break
        if title and number not in titles:
            titles[number] = title
    return titles


@dataclass
class Item:
    """Пункт параграфа: теория и упражнения."""

    number: int
    title: str
    theory: list[str] = field(default_factory=list)
    exercises: list[str] = field(default_factory=list)

    def theory_text(self) -> str:
        return "\n".join(self.theory).strip()

    def exercises_text(self) -> str:
        return "\n".join(self.exercises).strip()


@dataclass
class Section:
    """Параграф: пункты внутри него.

    В книгах без нумерованных пунктов (Атанасян) текст и задачи лежат прямо
    в параграфе — тогда они хранятся здесь, а не в пунктах.
    """

    number: int
    title: str
    items: list[Item] = field(default_factory=list)
    body: list[str] = field(default_factory=list)
    exercises: list[str] = field(default_factory=list)
    #: Блоки заданий, названные в книге: «Практические задания», «Задачи»…
    tasks: list[dict] = field(default_factory=list)
    #: Если парсер знает страницы сам (литература) — сохраняем их.
    page_start: int | None = None
    page_end: int | None = None

    def body_text(self) -> str:
        return "\n".join(self.body).strip()

    def exercises_text(self) -> str:
        return "\n".join(self.exercises).strip()


@dataclass
class Chapter:
    """Глава: параграфы внутри неё."""

    number: str
    title: str
    sections: list[Section] = field(default_factory=list)


@dataclass
class BookStructure:
    chapters: list[Chapter] = field(default_factory=list)
    loose_sections: list[Section] = field(default_factory=list)

    @property
    def sections(self) -> list[Section]:
        result: list[Section] = []
        for chapter in self.chapters:
            result.extend(chapter.sections)
        result.extend(self.loose_sections)
        return result

    @property
    def items(self) -> list[Item]:
        return [item for section in self.sections for item in section.items]

    def summary(self) -> dict[str, int]:
        return {
            "глав": len(self.chapters),
            "параграфов": len(self.sections),
            "пунктов": len(self.items),
            "с_упражнениями": sum(1 for item in self.items if item.exercises),
        }


_PAGE_MARKER_RE = re.compile(r"^##\s*Страница\s+\d+", re.IGNORECASE)


def _titles_match(first: str, second: str) -> bool:
    """Похожи ли названия параграфов: одно входит в другое или совпадает ≥60 %.

    Обрезанный колонтитул («§ 12. Разность квадратов») считается тем же
    параграфом, что и полное название.
    """
    left = " ".join(re.findall(r"[А-Яа-яЁёA-Za-z]{3,}", first.lower()))
    right = " ".join(re.findall(r"[А-Яа-яЁёA-Za-z]{3,}", second.lower()))
    if not left or not right:
        return False
    if left in right or right in left:
        return True
    left_words, right_words = set(left.split()), set(right.split())
    shared = len(left_words & right_words)
    return shared / min(len(left_words), len(right_words)) >= 0.6


def _find_same_section(
    sections_by_number: dict[int, list[Section]], number: int, title: str
) -> Section | None:
    """Найти уже разобранный § с тем же номером и похожим названием."""
    for candidate in sections_by_number.get(number, []):
        if _titles_match(candidate.title, title):
            return candidate
    return None


def _heading_is_footer_preview(lines: list[str], index: int) -> bool:
    """Заголовок внизу страницы — анонс следующего §, а не начало.

    Книга печатает название следующего параграфа перед разрывом страницы;
    такой строке предшествует текст, а сразу за ней идёт маркер страницы.
    """
    for line in lines[index + 1 : index + 3]:
        if not line.strip():
            continue
        return bool(_PAGE_MARKER_RE.match(line.strip()))
    return False


def parse_via_toc(markdown: str) -> BookStructure:
    """Построить дерево по печатному оглавлению и найти текст в книге.

    Запасной разбор для книг, где заголовки в теле разорваны колонтитулами:
    оглавление даёт точный порядок глав и параграфов, а текст режется по
    вхождениям названий в сам текст до оглавления.
    """
    lines = [" ".join(line.split()) for line in str(markdown or "").splitlines()]
    toc_start = None
    for index, line in enumerate(lines):
        if line.strip().lower().startswith("оглавление"):
            toc_start = index
            break
    if toc_start is None:
        return BookStructure()
    body_text = "\n".join(lines[:toc_start])
    toc = lines[toc_start:]

    book = BookStructure()
    chapter: Chapter | None = None
    section: Section | None = None
    pending_item: Item | None = None
    expected_item = 1
    for index, line in enumerate(toc):
        match = _CHAPTER_RE.match(line)
        if match:
            number = _roman(match.group(1))
            title = _clean_title(match.group(2))
            if not title:
                for follow in toc[index + 1 : index + 3]:
                    candidate = _strip_leaders(follow)
                    if _looks_like_title(candidate):
                        title = candidate
                        break
            if title and not any(chapter and chapter.number == number for chapter in book.chapters):
                chapter = Chapter(number=number, title=title)
                book.chapters.append(chapter)
                section = None
                expected_item = 1
            continue

        match = _SECTION_RE.match(line)
        if match and chapter is not None:
            title = _strip_leaders(match.group(2))
            if not title:
                continue
            section = Section(number=int(match.group(1)), title=title)
            chapter.sections.append(section)
            pending_item = None
            continue

        # Пункты из оглавления не создаём: текста у них нет, а параграф
        # с названием и полным текстом уже работает как лист.

    # Текст: идём по книге и нарезаем параграфы по их названиям.
    lowered_body = body_text.lower()
    sections = book.sections
    positions: list[tuple[int, Section]] = []
    pointer = 0
    for section in sections:
        needle = section.title.lower()
        found = lowered_body.find(needle, pointer)
        if found < 0:
            found = lowered_body.find(needle)
        if found < 0:
            continue
        positions.append((found, section))
        pointer = found + len(needle)
    positions.sort(key=lambda pair: pair[0])
    for order, (start, section) in enumerate(positions):
        end = positions[order + 1][0] if order + 1 < len(positions) else len(body_text)
        chunk = body_text[start:end]
        section.body = [chunk.strip()]
    return book


def parse_structure(markdown: str) -> BookStructure:
    """Разобрать MD учебника в дерево глав, параграфов и пунктов."""
    book = BookStructure()
    raw_lines = str(markdown or "").splitlines()
    lines = [" ".join(line.split()) for line in raw_lines]
    chapter: Chapter | None = None
    section: Section | None = None
    item: Item | None = None
    in_exercises = False
    in_task: dict | None = None
    expected_item = 1
    chapters_by_number: dict[str, Chapter] = {}
    sections_by_number: dict[int, list[Section]] = {}

    for index, line in enumerate(lines):
        if not line:
            continue

        match = _CHAPTER_RE.match(line)
        if match and not _heading_is_footer_preview(lines, index):
            number = _roman(match.group(1))
            title = _clean_title(match.group(2))
            known = chapters_by_number.get(number)
            if known is not None:
                # Колонтитул повторяет главу; название из оглавления уточняет её.
                if title and len(title) > len(known.title):
                    known.title = title
                chapter = known
                continue
            chapter = Chapter(number=number, title=title or f"Глава {number}")
            if not title:
                # Иногда название главы напечатано строкой ниже в теле книги.
                for follow in lines[index + 1 : index + 5]:
                    if not follow or _PAGE_MARKER_RE.match(follow):
                        continue
                    candidate = _strip_leaders(follow)
                    if _looks_like_title(candidate):
                        chapter.title = candidate
                        break
            chapters_by_number[number] = chapter
            book.chapters.append(chapter)
            section = None
            item = None
            in_exercises = False
            in_task = None
            continue

        match = _SECTION_RE.match(line)
        if match and not _heading_is_footer_preview(lines, index):
            number = int(match.group(1))
            title = _clean_title(match.group(2))
            if not title:
                continue
            # Номер § повторяется на каждой странице и в оглавлении, а в
            # некоторых книгах (Атанасян) нумерация в каждой главе начинается
            # заново. Правила: тот же номер подряд и похожее название — это
            # повторный заголовок; номер меньше предыдущего при другом названии
            # — новая глава начала свою нумерацию.
            known_section = _find_same_section(sections_by_number, number, title)
            if known_section is not None:
                if len(title) > len(known_section.title):
                    known_section.title = title
                section = known_section
                item = known_section.items[-1] if known_section.items else None
                in_exercises = False
                continue
            section = Section(number=number, title=title)
            sections_by_number.setdefault(number, []).append(section)
            if chapter is not None:
                chapter.sections.append(section)
            else:
                book.loose_sections.append(section)
            item = None
            in_exercises = False
            in_task = None
            continue

        if _EXERCISE_RE.match(line):
            marker = _clean_title(line)
            if section is not None and not marker.lower().startswith("упражнения"):
                # «Практические задания», «Задачи» и подобное — отдельный блок,
                # который в книге назван в оглавлении.
                block = {"title": marker, "lines": []}
                section.tasks.append(block)
                in_task = block
                in_exercises = False
            else:
                in_exercises = True
                in_task = None
            continue

        match = _ITEM_RE.match(line)
        if match and section is not None:
            number, title = int(match.group(1)), _clean_title(match.group(2))
            if number == expected_item and not _EXERCISE_START.match(title):
                item = Item(number=number, title=title)
                section.items.append(item)
                expected_item += 1
                in_exercises = False
                in_task = None
                continue
            if (
                item is not None
                and not in_exercises
                and _EXERCISE_START.match(title)
            ):
                # Книга без слова «Упражнения»: задачи начинаются сразу после
                # теории и опознаются по глаголу («Найдите», «Докажите»).
                in_exercises = True

        if in_task is not None:
            heading = _ITEM_RE.match(line)
            if heading and not _EXERCISE_START.match(_clean_title(heading.group(2))):
                # Внутри заданий снова пошла теория — блок заданий закончился.
                in_task = None
            else:
                in_task["lines"].append(line)
                continue
        if item is None:
            if section is None:
                continue
            # Книга без нумерованных пунктов: текст и задачи параграфа целиком.
            if in_exercises:
                section.exercises.append(line)
            else:
                section.body.append(line)
            continue
        if in_exercises:
            item.exercises.append(line)
        else:
            item.theory.append(line)

    # Названия глав из печатного оглавления: в теле книги они часто без имени.
    toc_titles = _toc_chapter_titles(lines)
    for chapter in book.chapters:
        title = toc_titles.get(chapter.number)
        if title:
            # Оглавление — источник истины: в теле книги название часто обрезано.
            chapter.title = title
    # Параграф до первой главы относится к первой главе, а не теряется.
    if book.loose_sections and book.chapters:
        first = book.chapters[0]
        first.sections = book.loose_sections + first.sections
        book.loose_sections = []
    # Порядок параграфов — по номеру, даже если заголовок встретился раньше.
    for chapter in book.chapters:
        chapter.sections.sort(key=lambda entry: entry.number)
        # Пустые параграфы — анонсы со дна страницы и строки оглавления.
        if any(section.items for section in chapter.sections):
            chapter.sections = [
                section for section in chapter.sections if section.items
            ]

    # Финальная привязка: глава и § каждого пункта — по печатному оглавлению.
    if book.items:
        direct = sum(1 for item in book.items if len(item.theory_text()) > 300)
        reassigned = reassign_by_toc(book, lines)
        after = sum(1 for item in reassigned.items if len(item.theory_text()) > 300)
        # Если по оглавлению текст пунктов потерялся — остаёмся на разборе тела.
        if after > 0 and after >= direct:
            return reassigned
    return book
