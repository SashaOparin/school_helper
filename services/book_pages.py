"""Страницы книги картинками: формулы и «деление в столбик» в тексте не читаются.

Распознанный MD теряет вёрстку формул: дроби, степени и примеры в столбик
рассыпаются на отдельные строки. Поэтому показываем саму страницу учебника.

Страницы рендерятся в JPG (ширина ~1650 px, качество 82) и один раз кладутся
рядом с книгой в `pages/pNNNN.jpg`. В базе живёт таблица `book_pages` —
привязка номера страницы к файлу, а в `toc_nodes.page_start/page_end` —
к какому диапазону страниц относится каждый § / пункт / глава.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import fitz  # PyMuPDF

from db import textbook_crud

_PAGE_RE = re.compile(r"^##\s*Страница\s+(\d+)", re.IGNORECASE)
_SECTION_RE = re.compile(r"^§\s*(\d+)\s*\.?\s*(.*)$")
_CHAPTER_RE = re.compile(r"^Глава\s+\d+", re.IGNORECASE)

MAX_PAGES = 60
PAGE_WIDTH = 1400
JPEG_QUALITY = 80

_CREATE_PAGES = """
CREATE TABLE IF NOT EXISTS book_pages (
    textbook_id INTEGER NOT NULL,
    page_number INTEGER NOT NULL,
    path TEXT NOT NULL,
    bytes INTEGER,
    PRIMARY KEY (textbook_id, page_number)
)
"""


def _connect() -> sqlite3.Connection:
    return sqlite3.connect(textbook_crud.DB_PATH)


def ensure_pages_table(connection: sqlite3.Connection) -> None:
    connection.execute(_CREATE_PAGES)
    connection.commit()


def _book_paths(textbook_id: int) -> tuple[Path, Path] | None:
    connection = sqlite3.connect(f"file:{textbook_crud.DB_PATH}?mode=ro", uri=True)
    try:
        row = connection.execute(
            "SELECT local_path FROM textbooks WHERE id = ?", (int(textbook_id),)
        ).fetchone()
    finally:
        connection.close()
    if not row:
        return None
    path = Path(row[0])
    folder = path.parent if path.is_file() else path
    md = folder / "book.md"
    pdf = folder / "book.pdf"
    if not md.exists() or not pdf.exists():
        return None
    return md, pdf


def section_pages(textbook_id: int, number: str, title: str) -> tuple[int, int] | None:
    """Диапазон страниц параграфа (включительно) по разметке MD."""
    paths = _book_paths(textbook_id)
    if paths is None:
        return None
    md_path, _ = paths
    lines = [" ".join(line.split()) for line in md_path.read_text(encoding="utf-8").splitlines()]
    start_page = None
    current_page = None
    for index, line in enumerate(lines):
        page_match = _PAGE_RE.match(line)
        if page_match:
            current_page = int(page_match.group(1))
            continue
        if current_page is None:
            continue
        section_match = _SECTION_RE.match(line)
        if section_match:
            found_number = int(section_match.group(1))
            if start_page is None:
                if found_number == int(number):
                    start_page = current_page
                continue
            # Заголовок § повторяется колонтитулом на каждой странице:
            # конец параграфа — только § с ДРУГИМ номером.
            if found_number != int(number):
                return (start_page, max(start_page, current_page - 1))
            continue
        if start_page is not None and _CHAPTER_RE.match(line):
            return (start_page, max(start_page, current_page - 1))
    if start_page is None:
        return None
    last = max(int(m.group(1)) for m in (_PAGE_RE.match(line) for line in lines) if m)
    return (start_page, last)


def page_file(textbook_id: int, page_number: int) -> Path | None:
    """JPG страницы: рендерим при первом обращении и запоминаем в базе."""
    paths = _book_paths(textbook_id)
    if paths is None:
        return None
    _, pdf_path = paths
    folder = pdf_path.parent / "pages"
    folder.mkdir(exist_ok=True)
    target = folder / f"p{int(page_number):04d}.jpg"
    connection = _connect()
    try:
        ensure_pages_table(connection)
        row = connection.execute(
            "SELECT path FROM book_pages WHERE textbook_id = ? AND page_number = ?",
            (int(textbook_id), int(page_number)),
        ).fetchone()
        if row and Path(row[0]).exists():
            return Path(row[0])
        if not target.exists():
            with fitz.open(pdf_path) as document:
                if page_number < 1 or page_number > document.page_count:
                    return None
                page = document[page_number - 1]
                zoom = PAGE_WIDTH / page.rect.width
                pixmap = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
                data = pixmap.tobytes("jpeg", jpg_quality=JPEG_QUALITY)
                if not page.get_text().strip():
                    # Скан без текстового слоя: подчищаем муар и бледность.
                    try:
                        from io import BytesIO

                        from PIL import Image, ImageFilter, ImageOps

                        with Image.open(BytesIO(data)) as image:
                            cleaned = ImageOps.autocontrast(image.convert("RGB"), cutoff=2)
                            cleaned = cleaned.filter(
                                ImageFilter.UnsharpMask(radius=1.5, percent=120, threshold=3)
                            )
                            buffer = BytesIO()
                            cleaned.save(buffer, format="JPEG", quality=JPEG_QUALITY)
                            data = buffer.getvalue()
                    except Exception:
                        pass
                target.write_bytes(data)
        connection.execute(
            "INSERT OR REPLACE INTO book_pages (textbook_id, page_number, path, bytes)"
            " VALUES (?, ?, ?, ?)",
            (int(textbook_id), int(page_number), str(target), target.stat().st_size),
        )
        connection.commit()
        return target
    finally:
        connection.close()


def section_images(textbook_id: int, number: str, title: str) -> list[Path]:
    """Все страницы параграфа файлами JPG (по порядку)."""
    bounds = section_pages(textbook_id, number, title)
    if bounds is None:
        return []
    first, last = bounds
    result: list[Path] = []
    for page_number in range(first, min(last, first + MAX_PAGES - 1) + 1):
        path = page_file(textbook_id, page_number)
        if path is not None:
            result.append(path)
    return result


_CREATE_OFFSETS = """
CREATE TABLE IF NOT EXISTS page_offsets (
    textbook_id INTEGER PRIMARY KEY,
    offset INTEGER NOT NULL,
    checked INTEGER NOT NULL DEFAULT 0
)
"""


def _md_section_pages(textbook_id: int) -> list[tuple[int, int, str]]:
    """Заголовки § тела в формате (страница, номер, название) — для калибровки."""
    return [(page, number, "") for page, number in _body_section_pages(textbook_id)]


def _body_section_pages(textbook_id: int) -> list[tuple[int, int]]:
    """Страницы заголовков § в ТЕЛЕ книги: допускаются «§1» без названия."""
    paths = _book_paths(textbook_id)
    if paths is None:
        return []
    md_path, _ = paths
    lines = [" ".join(line.split()) for line in md_path.read_text(encoding="utf-8").splitlines()]
    toc_start = len(lines)
    for index, line in enumerate(lines):
        if line.strip().lower().startswith("оглавление"):
            toc_start = index
            break
    page = None
    result: list[tuple[int, int]] = []
    for line in lines[:toc_start]:
        page_match = _PAGE_RE.match(line)
        if page_match:
            page = int(page_match.group(1))
            continue
        if page is None:
            continue
        section_match = re.match(r"^§\s*(\d{1,3})\s*\.?\s*(.*)$", line)
        if not section_match:
            continue
        result.append((page, int(section_match.group(1))))
    return result


def calibrate_offset(textbook_id: int) -> int:
    """Смещение «страница MD минус страница PDF» для книги (по заголовкам §)."""
    md_pages = _md_section_pages(textbook_id)[:8]
    paths = _book_paths(textbook_id)
    if not md_pages or paths is None:
        return 0
    deltas: list[int] = []
    with fitz.open(paths[1]) as document:
        for md_page, number, title in md_pages:
            pdf_page = _pdf_first(document, f"§ {number}", 1, document.page_count, top_only=True)
            if pdf_page is None:
                continue
            deltas.append(md_page - pdf_page)
    if not deltas:
        return 0
    best = max(set(deltas), key=deltas.count)
    if deltas.count(best) * 2 < len(deltas):
        return 0
    connection = _connect()
    try:
        connection.execute(_CREATE_OFFSETS)
        connection.execute(
            "INSERT OR REPLACE INTO page_offsets (textbook_id, offset, checked) VALUES (?, ?, ?)",
            (int(textbook_id), int(best), len(deltas)),
        )
        connection.commit()
    finally:
        connection.close()
    return int(best)


def book_offset(textbook_id: int) -> int:
    connection = _connect()
    try:
        connection.execute(_CREATE_OFFSETS)
        row = connection.execute(
            "SELECT offset FROM page_offsets WHERE textbook_id = ?", (int(textbook_id),)
        ).fetchone()
        connection.commit()
    finally:
        connection.close()
    return int(row[0]) if row else 0


def _pdf_first(document, needle: str, from_page: int, to_page: int, top_only: bool) -> int | None:
    """Первая страница PDF, где встречается строка (опционально — у верха листа)."""
    needle = (needle or "").strip()[:40]
    if not needle:
        return None
    first = max(1, from_page)
    last = min(to_page, document.page_count)
    for page_number in range(first, last + 1):
        page = document[page_number - 1]
        try:
            rects = page.search_for(needle)
        except Exception:
            return None
        if not rects:
            continue
        if top_only and min(rect.y0 for rect in rects) > page.rect.height * 0.25:
            continue
        return page_number
    return None


def _section_starts_pdf(textbook_id: int, sections: list[tuple[int, str, str]]) -> dict[int, int]:
    """Начала § по тексту PDF: «§ N» у верха страницы или название рядом."""
    paths = _book_paths(textbook_id)
    if paths is None:
        return {}
    starts: dict[int, int] = {}
    with fitz.open(paths[1]) as document:
        cursor = 1
        for node_id, number, title in sections:
            page = _pdf_first(document, f"§ {number}", cursor, document.page_count, top_only=True)
            if page is None:
                page = _pdf_first(document, " ".join(title.split()[:2]), cursor, document.page_count, top_only=False)
            if page is None:
                continue
            starts[node_id] = page
            cursor = page
    return starts


def _section_headings_legacy(textbook_id: int) -> list[tuple[int, int, str]]:
    paths = _book_paths(textbook_id)
    if paths is None:
        return []
    md_path, _ = paths
    lines = [" ".join(line.split()) for line in md_path.read_text(encoding="utf-8").splitlines()]
    page = None
    headings: list[tuple[int, int, str]] = []
    for index, line in enumerate(lines):
        page_match = _PAGE_RE.match(line)
        if page_match:
            page = int(page_match.group(1))
            continue
        if page is None:
            continue
        section_match = _SECTION_RE.match(line)
        if not section_match:
            continue
        title = section_match.group(2).strip(" .;:-")
        if len(title) < 3:
            continue
        # Анонс следующего § внизу страницы — не заголовок: за ним сразу
        # начинается новая страница.
        tail = [row for row in lines[index + 1 : index + 3] if row.strip()]
        if any(row.startswith("## Страница") for row in tail):
            continue
        headings.append((page, int(section_match.group(1)), title))
    return headings


def _same_title(left: str, right: str) -> bool:
    """Названия считаются теми же, если совпадают значимые слова начала."""
    left_words = [w for w in re.findall(r"[А-Яа-яЁёA-Za-z]{4,}", left.lower())][:4]
    right_low = right.lower()
    if not left_words:
        return False
    hits = sum(1 for word in left_words if word[:6] in right_low)
    return hits >= max(1, len(left_words) - 1)


_ITEM_RE = re.compile(r"^(\d{1,3})[.\s]\s*(.+)$")


def _item_headings(textbook_id: int) -> list[tuple[int, int, str]]:
    """Заголовки пунктов в теле книги: «N. Название» у верха страницы."""
    paths = _book_paths(textbook_id)
    if paths is None:
        return []
    md_path, _ = paths
    lines = [" ".join(line.split()) for line in md_path.read_text(encoding="utf-8").splitlines()]
    toc_start = len(lines)
    for index, line in enumerate(lines):
        if line.strip().lower().startswith("оглавление"):
            toc_start = index
            break
    page = None
    page_line = 0
    result: list[tuple[int, int, str]] = []
    for index, line in enumerate(lines[:toc_start]):
        page_match = _PAGE_RE.match(line)
        if page_match:
            page = int(page_match.group(1))
            page_line = index
            continue
        if page is None:
            continue
        item_match = _ITEM_RE.match(line)
        if not item_match:
            continue
        title = item_match.group(2).strip(" .;:-")
        if len(title) < 3 or title[:1].islower():
            continue
        # Заголовок пункта стоит в верхней части листа; упоминание в заданиях
        # ниже по странице — не заголовок.
        if index - page_line > 25:
            continue
        tail = [row for row in lines[index + 1 : index + 3] if row.strip()]
        if any(row.startswith("## Страница") for row in tail):
            continue
        result.append((page, int(item_match.group(1)), title))
    return result

def link_item_pages(textbook_id: int) -> int:
    """Пункты → страницы: заголовок «N. Название» из MD плюс смещение книги."""
    md_pages = _item_headings(textbook_id)
    if not md_pages:
        return 0
    offset = book_offset(textbook_id) or calibrate_offset(textbook_id)
    connection = _connect()
    try:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(toc_nodes)")}
        if "page_start" not in columns:
            connection.execute("ALTER TABLE toc_nodes ADD COLUMN page_start INTEGER")
        if "page_end" not in columns:
            connection.execute("ALTER TABLE toc_nodes ADD COLUMN page_end INTEGER")
        sections = connection.execute(
            "SELECT id, page_start, page_end FROM toc_nodes WHERE textbook_id = ? AND level = 'section'",
            (int(textbook_id),),
        ).fetchall()
        updated = 0
        for section_id, section_start, section_end in sections:
            if section_start is None:
                continue
            items = connection.execute(
                "SELECT id, number, title FROM toc_nodes WHERE parent_id = ? AND level = 'item' ORDER BY position",
                (section_id,),
            ).fetchall()
            starts: dict[int, int] = {}
            used: set[int] = set()
            for item_id, item_number, item_title in items:
                for index, (md_page, head_number, head_title) in enumerate(md_pages):
                    if index in used or int(head_number) != int(item_number):
                        continue
                    if not _same_title(item_title, head_title):
                        continue
                    page = max(1, md_page - offset)
                    if page < int(section_start) - 1 or page > int(section_end or page) + 1:
                        continue
                    used.add(index)
                    starts[item_id] = page
                    break
            ordered = sorted(starts.items(), key=lambda pair: pair[1])
            for position, (item_id, start) in enumerate(ordered):
                end = ordered[position + 1][1] - 1 if position + 1 < len(ordered) else int(section_end or start)
                end = max(start, end)
                connection.execute(
                    "UPDATE toc_nodes SET page_start = ?, page_end = ? WHERE id = ?",
                    (start, end, item_id),
                )
                updated += 1
        connection.commit()
        return updated
    finally:
        connection.close()


def _node_row(textbook_id: int, node_id: int):
    connection = sqlite3.connect(f"file:{textbook_crud.DB_PATH}?mode=ro", uri=True)
    try:
        return connection.execute(
            "SELECT id, parent_id, level, number, title, page_start, page_end FROM toc_nodes"
            " WHERE id = ? AND textbook_id = ?",
            (int(node_id), int(textbook_id)),
        ).fetchone()
    finally:
        connection.close()


def _next_node(textbook_id: int, node_id: int, parent_id: int | None):
    if parent_id is None:
        return None
    connection = sqlite3.connect(f"file:{textbook_crud.DB_PATH}?mode=ro", uri=True)
    try:
        return connection.execute(
            "SELECT number, title, level FROM toc_nodes WHERE parent_id = ? AND id > ?"
            " ORDER BY id LIMIT 1",
            (int(parent_id), int(node_id)),
        ).fetchone()
    finally:
        connection.close()


def _heading_needle(level: str, number: str, title: str) -> str:
    if level == "section":
        return f"§ {number}"
    words = (title or "").split()
    # Заголовки пунктов в PDF набраны с разрядкой, номер не находится;
    # ищем по первым словам названия.
    return " ".join(words[:2]) if words else f"{number}."


def _find_y(page, needle: str) -> float | None:
    try:
        rects = page.search_for(needle[:40])
    except Exception:
        return None
    if not rects:
        return None
    return min(rect.y0 for rect in rects)


def node_images_exact(textbook_id: int, node_id: int) -> list[Path]:
    """Страницы узла, обрезанные по его заголовкам: без соседних пунктов."""
    row = _node_row(textbook_id, node_id)
    if row is None or row[5] is None:
        return []
    _, parent_id, level, number, title, start, end = row
    following = _next_node(textbook_id, int(node_id), parent_id)
    paths = _book_paths(textbook_id)
    if paths is None:
        return []
    _, pdf_path = paths
    folder = pdf_path.parent / "pages"
    folder.mkdir(exist_ok=True)
    needle = _heading_needle(level, number, title)
    next_needle = (
        _heading_needle(following[2], following[0], following[1]) if following else None
    )
    result: list[Path] = []
    with fitz.open(pdf_path) as document:
        for page_number in range(int(start), min(int(end), int(start) + MAX_PAGES - 1) + 1):
            if page_number < 1 or page_number > document.page_count:
                continue
            page = document[page_number - 1]
            top = None
            bottom = None
            if page_number == int(start):
                top = _find_y(page, needle)
                # Заголовок в самом низу листа: текст пункта начинается
                # на следующей странице, пустой обрезок не нужен.
                if top is not None and top > page.rect.height * 0.8 and start != end:
                    continue
            if page_number == int(end) and next_needle:
                bottom = _find_y(page, next_needle)
            if top is None and bottom is None:
                target = folder / f"p{page_number:04d}.jpg"
                cached = page_file(textbook_id, page_number)
                if cached is not None:
                    result.append(cached)
                continue
            rect = page.rect
            clip = fitz.Rect(
                0,
                (top - 8) if top is not None else 0,
                rect.width,
                (bottom - 8) if bottom is not None else rect.height,
            )
            if clip.height <= 20:
                cached = page_file(textbook_id, page_number)
                if cached is not None:
                    result.append(cached)
                continue
            target = folder / f"n{int(node_id)}_{page_number:04d}.jpg"
            if not target.exists():
                zoom = PAGE_WIDTH / rect.width
                pixmap = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), clip=clip)
                target.write_bytes(pixmap.tobytes("jpeg", jpg_quality=JPEG_QUALITY))
            result.append(target)
    return result


def align_sections_to_items(textbook_id: int) -> int:
    """§ не может начинаться позже своего первого пункта — подтягиваем границы."""
    connection = _connect()
    try:
        sections = connection.execute(
            "SELECT id, page_start, page_end FROM toc_nodes WHERE textbook_id = ? AND level = 'section'",
            (int(textbook_id),),
        ).fetchall()
        updated = 0
        for section_id, start, end in sections:
            bounds = connection.execute(
                "SELECT MIN(page_start), MAX(page_end) FROM toc_nodes WHERE parent_id = ? AND level = 'item'",
                (section_id,),
            ).fetchone()
            if not bounds or bounds[0] is None:
                continue
            # Тянем только начало § к первому пункту. Конец § не расширяем:
            # у пункта бывает ложное совпадение заголовка в указателе/ответах,
            # и § раздувался до конца книги (глава I до стр. 376).
            new_start = min(int(start), int(bounds[0])) if start is not None else int(bounds[0])
            if new_start != start:
                connection.execute(
                    "UPDATE toc_nodes SET page_start = ? WHERE id = ?",
                    (new_start, section_id),
                )
                updated += 1
        for (chapter_id,) in connection.execute(
            "SELECT id FROM toc_nodes WHERE textbook_id = ? AND level = 'chapter'", (int(textbook_id),)
        ).fetchall():
            bounds = connection.execute(
                "SELECT MIN(page_start), MAX(page_end) FROM toc_nodes WHERE parent_id = ? AND level = 'section'",
                (chapter_id,),
            ).fetchone()
            if bounds and bounds[0] is not None:
                connection.execute(
                    "UPDATE toc_nodes SET page_start = ?, page_end = ? WHERE id = ?",
                    (bounds[0], bounds[1], chapter_id),
                )
        connection.commit()
        return updated
    finally:
        connection.close()


def link_items_sequential(textbook_id: int) -> int:
    """Добить привязку пунктов: внутри § берём заголовки по порядку и номеру."""
    headings = _item_headings(textbook_id)
    if not headings:
        return 0
    connection = _connect()
    try:
        sections = connection.execute(
            "SELECT id, page_start, page_end FROM toc_nodes WHERE textbook_id = ? AND level = 'section'",
            (int(textbook_id),),
        ).fetchall()
        updated = 0
        for section_id, start, end in sections:
            if start is None:
                continue
            items = connection.execute(
                "SELECT id, number, page_start FROM toc_nodes WHERE parent_id = ? AND level = 'item' ORDER BY position",
                (section_id,),
            ).fetchall()
            if not items:
                continue
            candidates = [
                (page, number)
                for page, number, _title in headings
                if int(start) <= page <= int(end or start)
            ]
            cursor = 0
            for item_id, item_number, current in items:
                if current is not None:
                    continue
                for index in range(cursor, len(candidates)):
                    page, number = candidates[index]
                    if int(number) == int(item_number):
                        connection.execute(
                            "UPDATE toc_nodes SET page_start = ? WHERE id = ?", (page, item_id)
                        )
                        cursor = index + 1
                        updated += 1
                        break
        connection.commit()
        return updated
    finally:
        connection.close()


def repair_item_pages(textbook_id: int) -> int:
    """Простая добивка: ищем название пункта в MD от предыдущего совпадения."""
    paths = _book_paths(textbook_id)
    if paths is None:
        return 0
    lines = [" ".join(l.split()).lower() for l in paths[0].read_text(encoding="utf-8").splitlines()]
    toc_start = len(lines)
    for index, line in enumerate(lines):
        if line.startswith("оглавление"):
            toc_start = index
            break
    connection = _connect()
    try:
        sections = connection.execute(
            "SELECT id, page_start, page_end FROM toc_nodes WHERE textbook_id = ? AND level = 'section'"
            " AND page_start IS NOT NULL ORDER BY page_start",
            (int(textbook_id),),
        ).fetchall()
        fixed = 0
        for section_id, start, end in sections:
            items = connection.execute(
                "SELECT id, number, title, page_start FROM toc_nodes WHERE parent_id = ? AND level = 'item' ORDER BY position",
                (section_id,),
            ).fetchall()
            if not items:
                continue
            cursor = 0
            pages: dict[int, int] = {}
            for item_id, number, title, current in items:
                if current is not None:
                    pages[item_id] = int(current)
                    continue
                words = [w for w in (title or "").lower().split() if len(w) > 3][:3]
                needle = " ".join(words[:2]) if words else (title or "").lower()[:20]
                found = None
                for index in range(cursor, toc_start):
                    if needle and needle in lines[index]:
                        page_mark = None
                        for back in range(index, -1, -1):
                            if lines[back].startswith("## страница"):
                                page_mark = int(lines[back].split()[-1])
                                break
                        if page_mark is not None and int(start) <= page_mark <= int(end or page_mark):
                            found = page_mark
                            cursor = index + 1
                            break
                if found is not None:
                    pages[item_id] = found
                    connection.execute(
                        "UPDATE toc_nodes SET page_start = ? WHERE id = ?", (found, item_id)
                    )
                    fixed += 1
            ordered = sorted(pages.items(), key=lambda pair: pair[1])
            for position, (item_id, page) in enumerate(ordered):
                limit = ordered[position + 1][1] if position + 1 < len(ordered) else int(end or page)
                connection.execute(
                    "UPDATE toc_nodes SET page_end = ? WHERE id = ?", (max(page, limit), item_id)
                )
        connection.commit()
        return fixed
    finally:
        connection.close()


def repair_from_toc(textbook_id: int) -> int:
    """Добить страницы по печатному оглавлению: «N. Название … 123»."""
    paths = _book_paths(textbook_id)
    if paths is None:
        return 0
    raw = [" ".join(l.split()) for l in paths[0].read_text(encoding="utf-8").splitlines()]
    toc_start = None
    for index, line in enumerate(raw):
        if line.lower().startswith("оглавление"):
            toc_start = index
            break
    if toc_start is None:
        return 0
    section_toc: list[tuple[int, int]] = []
    item_toc: list[tuple[int, str, int]] = []
    for line in raw[toc_start:]:
        match = re.match(r"^§\s*(\d{1,3})\s*\.?.*?(\d{1,3})\s*$", line)
        if match:
            section_toc.append((int(match.group(1)), int(match.group(2))))
            continue
        match = re.match(r"^(\d{1,3})\.\s*(.+?)\s*(?:\.\s*){3,}(\d{1,3})\s*$", line)
        if match:
            item_toc.append((int(match.group(1)), match.group(2).strip(" ."), int(match.group(3))))
    connection = _connect()
    try:
        sections = connection.execute(
            "SELECT id, number, page_start FROM toc_nodes WHERE textbook_id = ? AND level = 'section' AND page_start IS NOT NULL",
            (int(textbook_id),),
        ).fetchall()
        deltas = []
        for _sid, number, page in sections:
            for toc_number, printed in section_toc:
                if int(toc_number) == int(number):
                    deltas.append(int(page) - int(printed))
                    break
        offset = max(set(deltas), key=deltas.count) if deltas else 0
        fixed = 0
        for section_id, number, page in sections:
            items = connection.execute(
                "SELECT id, number, title, page_start FROM toc_nodes WHERE parent_id = ? AND level = 'item'",
                (section_id,),
            ).fetchall()
            for item_id, item_number, item_title, current in items:
                if current is not None:
                    continue
                words = [w for w in (item_title or "").lower().split() if len(w) > 3][:3]
                best = None
                for toc_number, toc_title, printed in item_toc:
                    if int(toc_number) != int(item_number):
                        continue
                    low = toc_title.lower()
                    if words and not any(word[:6] in low for word in words):
                        continue
                    best = printed
                    break
                if best is not None:
                    page_value = max(1, best + offset)
                    connection.execute(
                        "UPDATE toc_nodes SET page_start = ? WHERE id = ?", (page_value, item_id)
                    )
                    fixed += 1
        connection.commit()
        return fixed
    finally:
        connection.close()


def repair_item_by_number(textbook_id: int) -> int:
    """Последняя добивка: строка «N. …» с первым словом названия в теле."""
    paths = _book_paths(textbook_id)
    if paths is None:
        return 0
    raw = [" ".join(l.split()) for l in paths[0].read_text(encoding="utf-8").splitlines()]
    toc_start = len(raw)
    for index, line in enumerate(raw):
        if line.lower().startswith("оглавление"):
            toc_start = index
            break
    pages_by_number: dict[tuple[int, str], int] = {}
    page = None
    for line in raw[:toc_start]:
        if line.startswith("## Страница"):
            page = int(line.split()[-1])
            continue
        match = re.match(r"^(\d{1,3})\.\s*(.+)$", line)
        if not match or page is None:
            continue
        title = match.group(2).strip()
        if len(title) < 3:
            continue
        pages_by_number.setdefault((int(match.group(1)), title.lower()[:3]), page)
    connection = _connect()
    try:
        sections = connection.execute(
            "SELECT id FROM toc_nodes WHERE textbook_id = ? AND level = 'section'", (int(textbook_id),)
        ).fetchall()
        fixed = 0
        for (section_id,) in sections:
            items = connection.execute(
                "SELECT id, number, title, page_start FROM toc_nodes WHERE parent_id = ? AND level = 'item'",
                (section_id,),
            ).fetchall()
            for item_id, number, title, current in items:
                if current is not None:
                    continue
                key = (int(number), (title or "").lower()[:3])
                page_value = pages_by_number.get(key)
                if page_value is not None:
                    connection.execute(
                        "UPDATE toc_nodes SET page_start = ? WHERE id = ?", (page_value, item_id)
                    )
                    fixed += 1
        connection.commit()
        return fixed
    finally:
        connection.close()


def fix_item_ends(textbook_id: int) -> int:
    """Конец пункта — по началу следующего пункта.

    Если следующий пункт начинается в верхней части страницы, её не отдаём;
    если ниже (заголовок в середине листа) — страницу оставляем, иначе
    теряется конец текущего пункта.
    """
    paths = _book_paths(textbook_id)
    document = fitz.open(paths[1]) if paths is not None else None
    connection = _connect()
    try:
        sections = connection.execute(
            "SELECT id, page_end FROM toc_nodes WHERE textbook_id = ? AND level = 'section'",
            (int(textbook_id),),
        ).fetchall()
        updated = 0
        for section_id, section_end in sections:
            items = connection.execute(
                "SELECT id, page_start FROM toc_nodes WHERE parent_id = ? AND level = 'item'"
                " AND page_start IS NOT NULL ORDER BY page_start",
                (section_id,),
            ).fetchall()
            for position, (item_id, start) in enumerate(items):
                if position + 1 < len(items):
                    next_id, next_page = items[position + 1]
                    include = False
                    if document is not None:
                        row = connection.execute(
                            "SELECT title FROM toc_nodes WHERE id = ?", (next_id,)
                        ).fetchone()
                        words = (row[0] if row else "").split()
                        needle = " ".join(words[:2])
                        if needle and 1 <= next_page <= document.page_count:
                            page = document[next_page - 1]
                            y = _find_y(page, needle)
                            include = y is not None and y > page.rect.height * 0.5
                    end = next_page if include else max(start, next_page - 1)
                else:
                    end = max(start, int(section_end or start))
                connection.execute(
                    "UPDATE toc_nodes SET page_end = ? WHERE id = ?", (end, item_id)
                )
                updated += 1
        connection.commit()
        return updated
    finally:
        connection.close()
        if document is not None:
            document.close()


def node_images(textbook_id: int, node_id: int) -> list[Path]:
    """Страницы узла дерева (пункт, § или глава) по привязанному диапазону."""
    connection = sqlite3.connect(f"file:{textbook_crud.DB_PATH}?mode=ro", uri=True)
    try:
        row = connection.execute(
            "SELECT page_start, page_end FROM toc_nodes WHERE id = ? AND textbook_id = ?",
            (int(node_id), int(textbook_id)),
        ).fetchone()
    finally:
        connection.close()
    if not row or row[0] is None:
        return []
    first = max(1, int(row[0]))
    last = int(row[1]) if row[1] is not None else first
    result: list[Path] = []
    for page_number in range(first, min(last, first + MAX_PAGES - 1) + 1):
        path = page_file(textbook_id, page_number)
        if path is not None:
            result.append(path)
    return result


def link_toc_pages(textbook_id: int) -> int:
    """§ → страницы: последовательно по заголовкам в теле книги."""
    body = _body_section_pages(textbook_id)
    connection = _connect()
    try:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(toc_nodes)")}
        if "page_start" not in columns:
            connection.execute("ALTER TABLE toc_nodes ADD COLUMN page_start INTEGER")
        if "page_end" not in columns:
            connection.execute("ALTER TABLE toc_nodes ADD COLUMN page_end INTEGER")
        sections = connection.execute(
            "SELECT id, number FROM toc_nodes WHERE textbook_id = ? AND level = 'section' ORDER BY id",
            (int(textbook_id),),
        ).fetchall()
        if not sections:
            return 0
        starts: dict[int, int] = {}
        if body:
            cursor = 0
            for node_id, number in sections:
                for index in range(cursor, len(body)):
                    if int(body[index][1]) == int(number):
                        starts[node_id] = body[index][0]
                        cursor = index + 1
                        break
        if not starts:
            md_pages = _md_section_pages(textbook_id) if "_md_section_pages" in globals() else []
            used: set[int] = set()
            offset = calibrate_offset(textbook_id)
            for node_id, number in sections:
                for index, (md_page, head_number, head_title) in enumerate(md_pages):
                    if index in used or int(head_number) != int(number):
                        continue
                    used.add(index)
                    starts[node_id] = max(1, md_page - offset)
                    break
        ordered = sorted(starts.items(), key=lambda pair: pair[1])
        for position, (node_id, start) in enumerate(ordered):
            end = ordered[position + 1][1] - 1 if position + 1 < len(ordered) else start
            end = max(start, end)
            connection.execute(
                "UPDATE toc_nodes SET page_start = ?, page_end = ? WHERE id = ?",
                (start, end, node_id),
            )
        for (chapter_id,) in connection.execute(
            "SELECT id FROM toc_nodes WHERE textbook_id = ? AND level = 'chapter'", (int(textbook_id),)
        ).fetchall():
            bounds = connection.execute(
                "SELECT MIN(page_start), MAX(page_end) FROM toc_nodes WHERE parent_id = ? AND level = 'section'",
                (chapter_id,),
            ).fetchone()
            if bounds and bounds[0] is not None:
                connection.execute(
                    "UPDATE toc_nodes SET page_start = ?, page_end = ? WHERE id = ?",
                    (bounds[0], bounds[1], chapter_id),
                )
        connection.commit()
        return len(starts)
    finally:
        connection.close()


def pages_by_title(textbook_id: int, title: str) -> tuple[int, int] | None:
    """Страницы темы без номера §: ищем название в тексте книги."""
    paths = _book_paths(textbook_id)
    if paths is None:
        return None
    lines = [" ".join(line.split()).lower() for line in paths[0].read_text(encoding="utf-8").splitlines()]
    words = [w for w in (title or "").lower().split() if len(w) > 3][:3]
    if not words:
        words = [(title or "").lower()[:10]]
    page = None
    for index, line in enumerate(lines):
        match = _PAGE_RE.match(line)
        if match:
            page = int(match.group(1))
            continue
        if page is None or not all(word in line for word in words):
            continue
        current_page = page
        for follow in range(index + 1, len(lines)):
            next_page = _PAGE_RE.match(lines[follow])
            if next_page:
                current_page = int(next_page.group(1))
                continue
            line_text = lines[follow]
            is_heading = bool(re.match(r"^§\s*\d+", line_text)) or (
                line_text.isupper() and 5 < len(line_text) < 80
            )
            if is_heading and current_page > page:
                return (page, max(page, current_page - 1))
        return (page, current_page)
    return None


def subject(textbook_id: int) -> str:
    """Предмет книги — для выбора способа показа (страницы или текст)."""
    connection = sqlite3.connect(f"file:{textbook_crud.DB_PATH}?mode=ro", uri=True)
    try:
        row = connection.execute(
            "SELECT subject FROM textbooks WHERE id = ?", (int(textbook_id),)
        ).fetchone()
    finally:
        connection.close()
    return str(row[0]) if row and row[0] else ""
