"""Публикация новых учебников: находит страницу оглавления и вызывает CLI."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import fitz

BOOKS = [
    (
        "/root/books/_7_klass_ch_1_korovina_v_ja_2024.pdf",
        "Литература",
        "Коровина В.Я. и др. (часть 1)",
    ),
    (
        "/root/books/_7_klass_peryshkin_i_m__ivanov_a_i_2024.pdf",
        "Физика",
        "Перышкин И.М., Иванов А.И.",
    ),
    (
        "/root/books/e990e6f0f2_istorija_rosii_7_uchebnik_medinskij_2025.pdf",
        "История",
        "Мединский В.Р.",
    ),
]


def toc_page(pdf: Path) -> int | None:
    with fitz.open(pdf) as document:
        for number in range(1, min(document.page_count, 40) + 1):
            text = document[number - 1].get_text().lower()
            if "оглавление" in text or "содержание" in text:
                return number
    return None


def main() -> int:
    for path, subject, author in BOOKS:
        pdf = Path(path)
        page = toc_page(pdf)
        command = [
            sys.executable,
            "-m",
            "services.default_textbooks",
            "--grade",
            "7",
            "--subject",
            subject,
            "--author",
            author,
            "--pdf",
            str(pdf),
        ]
        if page:
            command += ["--toc-page", str(page)]
        print(f"→ {subject} · {author} (оглавление: {page})")
        result = subprocess.run(command, capture_output=True, text=True)
        tail = (result.stdout or "") + (result.stderr or "")
        print(tail.strip().splitlines()[-2:] if tail.strip() else "нет вывода")
    return 0


if __name__ == "__main__":
    sys.exit(main())
