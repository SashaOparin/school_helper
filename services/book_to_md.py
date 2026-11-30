"""Преобразование PDF-учебников в Markdown с локальными изображениями."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

from PIL import Image, ImageFilter, ImageOps
import pymupdf

logger = logging.getLogger(__name__)

#: Общий бюджет времени одного вызова convert(), секунды.
BUDGET_SEC = 120
#: Сколько страниц без текстового слоя разрешено отправлять в OCR за вызов.
MAX_OCR_PAGES = 8
#: Страница с меньшим числом символов считается страницей без текста.
MIN_TEXT_CHARS = 50
#: Тайм-аут одного запуска Tesseract, секунды.
OCR_TIMEOUT_SEC = 60
#: Сколько секунд после исчерпания бюджета ещё допустимо вычитывать текстовый слой.
TAIL_TEXT_BUDGET_SEC = 5.0

OCR_FAILED_NOTE = "[страница не распознана]"
OCR_LIMIT_NOTE = "[страница не распознана: лимит OCR]"
BUDGET_NOTE = "[страница не распознана: лимит времени]"


def _normalize_search(text: str) -> str:
    """Сравнивать текст без различия регистра, ё/е и пробела после «§»."""
    normalized = text.casefold().replace("ё", "е").replace("\x00", "§")
    return re.sub(r"§\s*(\d+)", r"§ \1", normalized)


def _heading_position(text: str, needle: str) -> int:
    """Позиция заголовка; «§ 1» не должен совпадать с «§ 14»."""
    section_only = bool(re.fullmatch(r"§ \d+", needle))
    start = text.find(needle)
    while start != -1:
        end = start + len(needle)
        if not section_only or end >= len(text) or not text[end].isdigit():
            return start
        start = text.find(needle, start + 1)
    return -1


#: Строка «## Страница N» в MD-представлении учебника.
_PAGE_MARKER = "## Страница"
#: Пунктирная строка оглавления: «. . . .» или «……».
_TOC_LEADER = re.compile(r"(?:\.\s*){3,}|(?:…\s*){2,}")
#: Номер страницы в хвосте строки оглавления.
_TOC_TRAILING_PAGE = re.compile(r"^\s*[.·…\s]*(\d{1,3})\s*$")
#: Заголовок параграфа в начале строки («§ 1», «§11»).
_SECTION_HEADING = re.compile(r"^\s*[§\x00]\s*\d")
_TOC_TITLES = ("содержание", "оглавление")


def _page_numbers(lines: list[str]) -> list[int]:
    """Номер страницы MD для каждой строки (0 — до первого маркера)."""
    pages: list[int] = []
    current = 0
    for line in lines:
        if line.startswith(_PAGE_MARKER):
            match = re.search(r"(\d+)", line)
            current = int(match.group(1)) if match else current + 1
        pages.append(current)
    return pages


def _toc_pages(lines: list[str], pages: list[int]) -> set[int]:
    """Страницы, похожие на оглавление: «Содержание» или 3+ строки «§ …»."""
    by_page: dict[int, list[str]] = {}
    for line, page in zip(lines, pages):
        by_page.setdefault(page, []).append(line)
    result: set[int] = set()
    for page, page_lines in by_page.items():
        text = "\n".join(page_lines).strip()
        if not text:
            continue
        first = text.splitlines()[0].strip().casefold()
        if any(first.startswith(title) for title in _TOC_TITLES):
            result.add(page)
            continue
        section_lines = sum(
            1 for line in page_lines if _SECTION_HEADING.match(line)
        )
        if section_lines >= 3:
            result.add(page)
    return result


def _line_looks_like_toc(
    line: str, needle: str, next_line: str | None
) -> bool:
    """Отличить пункт оглавления от заголовка главы."""
    normalized = _normalize_search(line)
    if _TOC_LEADER.search(normalized):
        return True
    position = _heading_position(normalized, needle)
    if position == -1:
        return False
    trailing = _TOC_TRAILING_PAGE.match(normalized[position + len(needle) :])
    if trailing and 1 <= int(trailing.group(1)) <= 400:
        return True
    if next_line is not None:
        following = next_line.strip()
        if following.isdigit() and 1 <= int(following) <= 400:
            return True
    return False


def is_toc_text(text: str, limit: int = 400) -> bool:
    """Похоже ли начало текста на пунктирное оглавление."""
    head = text[:limit]
    if len(_TOC_LEADER.findall(head)) >= 2:
        return True
    if re.search(r"(?:\.\s*){6,}\s*$", head, re.MULTILINE):
        return True
    return bool(re.search(r"(?:\.\s*){3,}\s*\d{1,3}\b", head))


def find_section(
    md_path: str | Path, heading: str, max_chars: int = 8000
) -> str:
    """Вернуть самый длинный фрагмент главы, пропуская оглавление."""
    if max_chars <= 0:
        return ""
    needle = _normalize_search(heading)
    if not needle:
        return ""
    lines = Path(md_path).read_text(encoding="utf-8").splitlines()
    pages = _page_numbers(lines)
    toc_pages = _toc_pages(lines, pages)
    candidates: list[tuple[int, str]] = []
    for start, line in enumerate(lines):
        if _heading_position(_normalize_search(line), needle) == -1:
            continue
        end = start + 1
        while (
            end < len(lines)
            and not lines[end].startswith(_PAGE_MARKER)
            and not _SECTION_HEADING.match(lines[end])
        ):
            end += 1
        section = "\n".join(lines[start:end]).strip()
        page = pages[start]
        next_line = lines[start + 1] if start + 1 < len(lines) else None
        if page in toc_pages or _line_looks_like_toc(line, needle, next_line):
            continue
        candidates.append((page, section))
    if not candidates:
        return ""
    # Если заголовок встретился и в первых страницах, и дальше, первые
    # считаем оглавлением: настоящая глава обычно расположена позже.
    later = [item for item in candidates if item[0] > 10]
    pool = later or candidates
    best = max(pool, key=lambda item: len(item[1]))
    return best[1][:max_chars]


def _ocr_page(page, timeout_sec: float = OCR_TIMEOUT_SEC) -> str:
    """Отрендерить страницу в 200 dpi и распознать русский текст Tesseract."""
    with tempfile.TemporaryDirectory(prefix="book-to-md-") as directory:
        work_dir = Path(directory)
        rendered_path = work_dir / "page.png"
        prepared_path = work_dir / "prepared.png"
        page.get_pixmap(dpi=200).save(str(rendered_path))

        with Image.open(rendered_path) as source:
            image = ImageOps.autocontrast(source.convert("L"))
            image = image.resize(
                (image.width * 2, image.height * 2),
                Image.Resampling.LANCZOS,
            )
            image = image.filter(ImageFilter.SHARPEN)
            image.save(prepared_path)

        environment = os.environ.copy()
        environment["TESSDATA_PREFIX"] = (
            os.environ.get("TESSDATA_PREFIX") or "C:/Users/Lenovo/tessdata"
        )
        executable = shutil.which("tesseract") or (
            r"C:\Program Files\Tesseract-OCR\tesseract.exe"
        )
        command = [
            executable,
            str(prepared_path),
            "stdout",
            "--psm",
            "4",
            "-l",
            "rus",
        ]
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            env=environment,
            check=False,
        )

    if completed.returncode != 0:
        details = (completed.stderr or "").strip()[:500]
        raise RuntimeError(
            f"Tesseract завершился с кодом {completed.returncode}: {details}"
        )
    return completed.stdout.strip()


def _extract_page_images(
    document, page, page_number: int, image_dir: Path
) -> list[str]:
    """Сохранить изображения страницы и вернуть их относительные MD-пути."""
    links: list[str] = []
    for image_number, image_info in enumerate(page.get_images(full=True), start=1):
        payload = document.extract_image(image_info[0])
        extension = payload["ext"]
        filename = f"page_{page_number}_{image_number}.{extension}"
        (image_dir / filename).write_bytes(payload["image"])
        links.append(f"![рис. {page_number}.{image_number}](img/{filename})")
    return links


def _convert_sync(
    pdf_path: str | Path,
    out_dir: str | Path,
    budget_sec: float = BUDGET_SEC,
    max_ocr_pages: int = MAX_OCR_PAGES,
) -> dict:
    """Синхронная часть конвертации, запускаемая вне цикла событий.

    Бюджет времени проверяется перед каждой страницей: как только он исчерпан,
    оставшиеся страницы попадают в MD с пометкой, а не теряются. OCR выполняется
    только для страниц без текстового слоя и не более ``max_ocr_pages`` раз.
    """
    started = time.monotonic()
    deadline = started + max(0.0, float(budget_sec))
    tail_deadline = deadline + TAIL_TEXT_BUDGET_SEC
    output = Path(out_dir)
    image_dir = output / "img"
    image_dir.mkdir(parents=True, exist_ok=True)
    md_path = output / "book.md"
    markdown_pages: list[str] = []
    chars = 0
    ocr_pages = 0
    ocr_skipped_pages = 0
    failed_pages = 0
    images = 0
    truncated = False

    with pymupdf.open(pdf_path) as document:
        if len(document) > 400:
            raise ValueError("PDF содержит больше 400 страниц.")
        for page_number, page in enumerate(document, start=1):
            if time.monotonic() >= deadline:
                # Бюджет исчерпан: страницу не рендерим и в OCR не отправляем,
                # но текстовый слой (дешёвая операция) стараемся сохранить.
                truncated = True
                text = ""
                if time.monotonic() < tail_deadline:
                    text = page.get_text().strip()
                if len(text) >= MIN_TEXT_CHARS:
                    chars += len(text)
                    text = f"{text}\n\n{BUDGET_NOTE}"
                else:
                    text = BUDGET_NOTE
                    failed_pages += 1
                markdown_pages.append(f"## Страница {page_number}\n\n{text}")
                continue

            text = page.get_text().strip()
            text_chars = len(text)
            if len(text) < MIN_TEXT_CHARS:
                if ocr_pages >= max_ocr_pages:
                    truncated = True
                    ocr_skipped_pages += 1
                    failed_pages += 1
                    markdown_pages.append(
                        f"## Страница {page_number}\n\n{OCR_LIMIT_NOTE}"
                    )
                    continue
                ocr_pages += 1
                remaining = deadline - time.monotonic()
                try:
                    text = _ocr_page(
                        page,
                        timeout_sec=min(float(OCR_TIMEOUT_SEC), remaining),
                    ).strip()
                    text_chars = len(text)
                    if not text:
                        text = OCR_FAILED_NOTE
                        text_chars = 0
                        failed_pages += 1
                except (OSError, RuntimeError, subprocess.SubprocessError):
                    text = OCR_FAILED_NOTE
                    text_chars = 0
                    failed_pages += 1
            chars += text_chars
            image_links = _extract_page_images(
                document, page, page_number, image_dir
            )
            images += len(image_links)
            page_markdown = f"## Страница {page_number}\n\n{text}"
            if image_links:
                page_markdown += "\n\n" + "\n".join(image_links)
            markdown_pages.append(page_markdown)
        pages = len(document)

    if time.monotonic() >= deadline:
        truncated = True
    elapsed = time.monotonic() - started

    md_path.write_text("\n\n".join(markdown_pages) + "\n", encoding="utf-8")
    logger.info(
        "PDF→MD: %s стр., OCR %s стр., пропущено OCR %s, ошибок %s, "
        "символов %s, %.1f с, лимит %s с%s",
        pages,
        ocr_pages,
        ocr_skipped_pages,
        failed_pages,
        chars,
        elapsed,
        budget_sec,
        " (результат обрезан)" if truncated else "",
    )
    return {
        "md_path": str(md_path),
        "pages": pages,
        "ocr_pages": ocr_pages,
        "ocr_skipped_pages": ocr_skipped_pages,
        "images": images,
        "chars": chars,
        "failed_pages": failed_pages,
        "truncated": truncated,
        "budget_sec": budget_sec,
        "elapsed_sec": round(elapsed, 1),
    }


async def convert(
    pdf_path: str | Path,
    out_dir: str | Path,
    budget_sec: float = BUDGET_SEC,
    max_ocr_pages: int = MAX_OCR_PAGES,
) -> dict:
    """Преобразовать PDF в book.md и сохранить изображения рядом с ним.

    ``budget_sec`` ограничивает общее время конвертации: страницы, до которых
    очередь не дошла, записываются в MD с пометкой «[страница не распознана:
    лимит времени]», а результат получает ``truncated=True``.
    """
    return await asyncio.to_thread(
        _convert_sync, pdf_path, out_dir, budget_sec, max_ocr_pages
    )

