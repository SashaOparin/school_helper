"""Выбор парсера книги по её собственной разметке.

Каждый парсер возвращает одинаковое дерево ``BookStructure``, поэтому бот не
знает, каким именно парсером собрана книга. Здесь только признаки:

* геометрическая разметка — много блоков «Практические задания» и пункты без
  сквозной нумерации заголовков;
* всё остальное — универсальный разбор (главы, §, пункты, упражнения).
"""

from __future__ import annotations

import re

from services.book_structure import parse_structure
from services.parsers.geometry import parse_geometry
from services.parsers.physics import parse_physics
from services.parsers.biology import parse_biology
from services.parsers.literature import parse_literature


def pick_parser(markdown: str):
    """Вернуть функцию разбора, подходящую этой книге."""
    text = str(markdown or "").lower()
    practical = text.count("практические задания")
    exercises = text.count("упражнения")
    # Геометрия: много «Практических заданий» и почти нет блоков «Упражнения».
    if practical >= 3 and practical > exercises:
        return parse_geometry
    # Физика (Белага): в MD остались только канонические заголовки, которые
    # расставил scripts/normalize_physics_headings.py, и нет «Упражнений».
    if "инженеры будущего" in text and exercises < 3:
        return parse_physics
    # Биология (Пасечник): §-книга про животных, без «Упражнений» и без пунктов.
    if text.count("животн") > 80 and exercises < 3 and "§ 1." in text:
        return parse_biology
    # Литература: содержание с произведениями, «§» нет.
    if "литератур" in text and "§" not in text[:20000] and "содержание" in text.lower():
        return parse_literature
    return parse_structure


def parser_name(markdown: str) -> str:
    """Имя выбранного парсера — для логов и проверок."""
    return pick_parser(markdown).__name__
