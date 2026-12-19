"""Проверка PDF до сохранения: сигнатура, структура, опасные элементы.

Файлы приходят от учеников, поэтому недостаточно проверить сигнатуру:
документ должен открываться, иметь разумное число страниц и не нести
встроенных программ, автозапуска и вложений. Разбор повреждённого файла
может занять произвольное время, поэтому для файлов на диске он идёт
в отдельном процессе с тайм-аутом.
"""

from __future__ import annotations

import logging
import multiprocessing
import queue
from pathlib import Path

import pymupdf

logger = logging.getLogger(__name__)

MAX_PDF_BYTES = 20 * 1024 * 1024
MIN_PDF_PAGES = 1
MAX_PDF_PAGES = 400
ANALYSIS_TIMEOUT = 30.0

UNCHECKED_REASON = "файл не удалось проверить"

REASON_EMPTY = "файл пустой"
REASON_TOO_BIG = "файл больше 20 МБ"
REASON_NOT_PDF = "это не PDF-файл"
REASON_BROKEN = "файл повреждён и не открывается"
REASON_PASSWORD = "файл защищён паролем"
REASON_NO_PAGES = "в нём нет страниц"
REASON_TOO_MANY_PAGES = f"в нём больше {MAX_PDF_PAGES} страниц"
REASON_SCRIPTS = "в нём есть встроенные программы"
REASON_LAUNCH = "в нём есть команды автозапуска"
REASON_ATTACHMENTS = "в нём есть вложения"


def _verdict(
    ok: bool,
    reason: str = "",
    *,
    pages: int | None = None,
    encrypted: bool = False,
    has_js: bool = False,
    has_launch: bool = False,
    has_embedded: bool = False,
) -> dict:
    """Собрать результат проверки с одинаковым набором полей."""
    return {
        "ok": ok,
        "reason": reason,
        "pages": pages,
        "encrypted": bool(encrypted),
        "has_js": bool(has_js),
        "has_launch": bool(has_launch),
        "has_embedded": bool(has_embedded),
    }


def _catalog_action_flags(document) -> tuple[bool, bool]:
    """Найти /JavaScript и /Launch в каталоге документа и его действиях."""
    has_js = False
    has_launch = False
    try:
        catalog = document.pdf_catalog()
        keys = {str(key).strip().lower() for key in document.xref_get_keys(catalog)}
    except Exception:  # noqa: BLE001 — битый каталог уже отсеян ниже
        return False, False

    if "javascript" in keys:
        has_js = True
    if "launch" in keys:
        has_launch = True

    for path in ("Names/JavaScript", "OpenAction", "AA"):
        try:
            kind, value = document.xref_get_key(catalog, path)
        except Exception:  # noqa: BLE001 — отсутствующий ключ не считается ошибкой
            continue
        if kind == "null":
            continue
        if path == "Names/JavaScript":
            # Само наличие дерева имён JavaScript уже означает скрипты.
            has_js = True
            continue
        body = str(value or "")
        if kind == "xref":
            try:
                xref = int(body.split()[0])
                body = document.xref_object(xref, compressed=True)
            except Exception:  # noqa: BLE001
                continue
        lowered = str(body or "").lower()
        if "/javascript" in lowered or "/js" in lowered:
            has_js = True
        if "/launch" in lowered:
            has_launch = True
    return has_js, has_launch


def _embedded_files_count(document) -> int:
    """Число вложений: имя метода зависит от версии PyMuPDF."""
    for name in ("embedded_files_count", "embfile_count"):
        method = getattr(document, name, None)
        if callable(method):
            try:
                return int(method())
            except Exception:  # noqa: BLE001
                continue
    return 0


def _has_embedded_names(document) -> bool:
    """Есть ли в каталоге дерево имён вложений."""
    try:
        catalog = document.pdf_catalog()
        kind, _value = document.xref_get_key(catalog, "Names/EmbeddedFiles")
    except Exception:  # noqa: BLE001
        return False
    return kind != "null"


def _too_big_reason(max_bytes: int) -> str:
    if max_bytes == MAX_PDF_BYTES:
        return REASON_TOO_BIG
    return f"файл больше {max_bytes // (1024 * 1024)} МБ"


def validate_pdf_bytes(data: bytes, max_bytes: int = MAX_PDF_BYTES) -> dict:
    """Проверить PDF-байты и вернуть вердикт без имён файлов и содержимого."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        return _verdict(False, REASON_EMPTY)
    data = bytes(data)
    if not data:
        return _verdict(False, REASON_EMPTY)
    if len(data) > max_bytes:
        return _verdict(False, _too_big_reason(max_bytes))
    if not data.startswith(b"%PDF-"):
        return _verdict(False, REASON_NOT_PDF)

    try:
        with pymupdf.open(stream=data, filetype="pdf") as document:
            encrypted = bool(document.is_encrypted or document.needs_pass)
            if encrypted:
                return _verdict(False, REASON_PASSWORD, encrypted=True)

            pages = int(len(document))
            if pages < MIN_PDF_PAGES:
                return _verdict(False, REASON_NO_PAGES, pages=pages)
            if pages > MAX_PDF_PAGES:
                return _verdict(
                    False, REASON_TOO_MANY_PAGES, pages=pages
                )

            has_js, has_launch = _catalog_action_flags(document)
            embedded = _embedded_files_count(document) > 0 or _has_embedded_names(
                document
            )
            if has_js:
                return _verdict(
                    False,
                    REASON_SCRIPTS,
                    pages=pages,
                    has_js=True,
                    has_launch=has_launch,
                    has_embedded=embedded,
                )
            if has_launch:
                return _verdict(
                    False,
                    REASON_LAUNCH,
                    pages=pages,
                    has_launch=True,
                    has_embedded=embedded,
                )
            if embedded:
                return _verdict(
                    False, REASON_ATTACHMENTS, pages=pages, has_embedded=True
                )
    except Exception:  # noqa: BLE001 — любая ошибка разбора означает отказ
        return _verdict(False, REASON_BROKEN)

    return _verdict(True, pages=pages)


def _analyze_file_child(path: str, results) -> None:
    """Прочитать файл и проверить его внутри отдельного процесса."""
    try:
        verdict = validate_pdf_bytes(Path(path).read_bytes())
    except Exception:  # noqa: BLE001 — дочерний процесс не должен падать молча
        verdict = _verdict(False, UNCHECKED_REASON)
    results.put(verdict)


def safe_analyze(path: str | Path, timeout: float = ANALYSIS_TIMEOUT) -> dict:
    """Проверить файл на диске в отдельном процессе; при сбое — отказ."""
    try:
        size = Path(path).stat().st_size
    except OSError:
        return _verdict(False, UNCHECKED_REASON)
    if size < 1:
        return _verdict(False, REASON_EMPTY)
    if size > MAX_PDF_BYTES:
        return _verdict(False, REASON_TOO_BIG)

    try:
        context = multiprocessing.get_context("spawn")
        results = context.Queue()
        process = context.Process(
            target=_analyze_file_child,
            args=(str(path), results),
            daemon=True,
        )
        process.start()
    except (OSError, ValueError):
        logger.warning("Проверка PDF: не удалось запустить отдельный процесс")
        return _verdict(False, UNCHECKED_REASON)

    try:
        process.join(timeout)
        if process.is_alive():
            process.terminate()
            process.join(5)
            if process.is_alive():
                process.kill()
                process.join()
            # Ни путь, ни содержимое файла в лог не попадают.
            logger.warning("Проверка PDF не уложилась в %.0f с", timeout)
            return _verdict(False, UNCHECKED_REASON)
        if process.exitcode:
            logger.warning(
                "Проверка PDF: отдельный процесс завершился с кодом %s",
                process.exitcode,
            )
            return _verdict(False, UNCHECKED_REASON)
        try:
            result = results.get(timeout=1.0)
        except queue.Empty:
            logger.warning("Проверка PDF: отдельный процесс не вернул результат")
            return _verdict(False, UNCHECKED_REASON)
    finally:
        results.cancel_join_thread()
        results.close()

    if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
        logger.warning("Проверка PDF: отдельный процесс вернул пустой ответ")
        return _verdict(False, UNCHECKED_REASON)
    return result
