"""Загрузка учебника файлом или фотографиями и список «Мои учебники»."""

from __future__ import annotations

import asyncio
import base64
import logging
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from config.settings import is_admin
from config.states import BOOK_PDF, BOOK_PHOTOS, BOOK_TOC
from db import textbook_crud
from db.users_crud import get_user
from handlers.ui import safe_answer, safe_edit
from services import book_to_md, textbook_lookup, textbook_recognition
from services.llm import LLMError
from services.book_store import delete_book_files, list_user_books, save_pdf
from services.file_guard import UNCHECKED_REASON, validate_pdf_bytes

logger = logging.getLogger(__name__)

# Bot API не отдаёт ботам файлы больше 20 МБ, даже если Telegram
# принимает документ от ученика.
TELEGRAM_FILE_LIMIT = 20 * 1024 * 1024

BOOK_PDF_LIMIT_TEXT = (
    f"PDF до {TELEGRAM_FILE_LIMIT // (1024 * 1024)} МБ — это ограничение Telegram. "
    "Если файл больше, сожмите или разбейте на части."
)
BOOK_PDF_TOO_LARGE_TEXT = f"Файл не принят.\n{BOOK_PDF_LIMIT_TEXT}"
BOOK_PDF_REJECTED_TEXT = (
    "Файл не похож на обычный учебник PDF: {reason}. Пришлите другой файл."
)
BOOK_PDF_TEXT = (
    "Загрузка учебника.\n\n"
    "Пришли PDF учебника или выбери загрузку по фотографиям. "
    "Для PDF без оглавления можно прислать его фото.\n"
    f"{BOOK_PDF_LIMIT_TEXT}"
)
BOOK_TOC_TEXT = (
    "Пришли фото оглавления учебника.\n"
    "Темы будут распознаны и сохранены в порядке оглавления."
)
BOOK_RECOGNIZING_TEXT = (
    "Подождите, ваш учебник распознаётся (это может занять несколько минут). "
    "Приходите после распознавания — или пришлите другую версию PDF с текстом."
)
BOOK_PHOTO_STEPS = (
    "Пришли фото лицевой стороны обложки.",
    "Теперь пришли фото оборотной стороны обложки.",
    "Пришли фото оглавления.",
)
MAX_BOOK_PHOTO_BYTES = 5 * 1024 * 1024

BOOK_LIST_EMPTY_TEXT = (
    "Учебников пока нет.\n"
    "Загрузите PDF — он появится здесь вместе со статусом распознавания."
)
BOOK_ADMIN_ONLY_TEXT = (
    "Учебники добавляет только администрация.\n"
    "Если нужного учебника нет — напишите, и его добавят."
)

# Сильные ссылки на фоновые задачи: иначе сборщик мусора может их снять.
_BACKGROUND_TASKS: set[asyncio.Task] = set()


def _markup(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(rows)


def _back_markup() -> InlineKeyboardMarkup:
    return _markup(
        [
            [InlineKeyboardButton("Загрузить по фотографиям", callback_data="book_cover")],
            [InlineKeyboardButton("Мои учебники", callback_data="book_list")],
            [InlineKeyboardButton("Назад", callback_data="settings_menu")],
        ]
    )


def _limit_markup() -> InlineKeyboardMarkup:
    """Кнопки отказа по размеру файла."""
    return _markup(
        [
            [
                InlineKeyboardButton("Назад", callback_data="settings_menu"),
                InlineKeyboardButton("В меню", callback_data="main_menu"),
            ]
        ]
    )


def _pdf_ready_markup() -> InlineKeyboardMarkup:
    return _markup(
        [
            [
                InlineKeyboardButton(
                    "Загрузить оглавление (фото)", callback_data="book_toc"
                )
            ],
            [
                InlineKeyboardButton("Мои учебники", callback_data="book_list"),
                InlineKeyboardButton("Готово", callback_data="book_done"),
            ],
        ]
    )


def _toc_back_markup() -> InlineKeyboardMarkup:
    return _markup(
        [[InlineKeyboardButton("Назад", callback_data="book_start")]]
    )


def _toc_ready_markup() -> InlineKeyboardMarkup:
    return _markup(
        [
            [InlineKeyboardButton("Готово", callback_data="book_done")],
            [InlineKeyboardButton("Назад", callback_data="book_start")],
        ]
    )


async def _send_or_edit(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    markup: InlineKeyboardMarkup,
) -> None:
    query = update.callback_query
    if query is not None:
        await safe_answer(query)
        await safe_edit(query, text=text, reply_markup=markup)
    else:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=text,
            reply_markup=markup,
        )


async def start_book_upload(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    """Начать загрузку нового учебника (только для администратора)."""
    _clear_upload(context)
    if not is_admin(update.effective_user.id):
        await _send_or_edit(
            update,
            context,
            BOOK_ADMIN_ONLY_TEXT,
            _markup(
                [[InlineKeyboardButton("Назад", callback_data="settings_menu")]]
            ),
        )
        from config.states import SETTINGS

        return SETTINGS
    await _send_or_edit(update, context, BOOK_PDF_TEXT, _back_markup())
    return BOOK_PDF


def _clear_upload(context: ContextTypes.DEFAULT_TYPE) -> None:
    for key in (
        "book_pdf", "book_filename", "book_textbook_id", "book_topics_count", "book_cover_images"
    ):
        context.user_data.pop(key, None)


async def start_cover_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _clear_upload(context)
    if not is_admin(update.effective_user.id):
        await _send_or_edit(
            update,
            context,
            BOOK_ADMIN_ONLY_TEXT,
            _markup(
                [[InlineKeyboardButton("Назад", callback_data="settings_menu")]]
            ),
        )
        from config.states import SETTINGS

        return SETTINGS
    await _send_or_edit(update, context, BOOK_PHOTO_STEPS[0], _toc_back_markup())
    return BOOK_PHOTOS


async def _photo_data_url(update: Update) -> str:
    photo = update.effective_message.photo[-1]
    if (getattr(photo, "file_size", None) or 0) > MAX_BOOK_PHOTO_BYTES:
        raise ValueError("Большое фото")
    telegram_file = await photo.get_file()
    data = await telegram_file.download_as_bytearray()
    if not data or len(data) > MAX_BOOK_PHOTO_BYTES:
        raise ValueError("Пустое или большое фото")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        mime = "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


async def _save_photo_book(user_id: int, metadata: dict, titles: list[str]) -> tuple[int, int]:
    await textbook_crud.ensure_tables()
    for book in await textbook_crud.get_textbooks(user_id):
        if all(
            book.get(field) == metadata.get(field)
            for field in ("title", "author", "subject", "publisher", "year")
        ):
            textbook_id = int(book["id"])
            break
    else:
        textbook_id = await textbook_crud.add_textbook(user_id, metadata)
    count = await textbook_crud.append_topics(textbook_id, titles)
    return textbook_id, count


async def handle_cover_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await _send_or_edit(
            update,
            context,
            BOOK_ADMIN_ONLY_TEXT,
            _markup(
                [[InlineKeyboardButton("Назад", callback_data="settings_menu")]]
            ),
        )
        from config.states import SETTINGS

        return SETTINGS
    images = context.user_data.setdefault("book_cover_images", [])
    try:
        image = await _photo_data_url(update)
    except (IndexError, OSError, TelegramError, ValueError):
        await _send_or_edit(
            update,
            context,
            f"Фото не удалось открыть. {BOOK_PHOTO_STEPS[len(images)]}",
            _toc_back_markup(),
        )
        return BOOK_PHOTOS
    if len(images) < 2:
        images.append(image)
        await _send_or_edit(update, context, BOOK_PHOTO_STEPS[len(images)], _toc_back_markup())
        return BOOK_PHOTOS

    user_id = update.effective_user.id
    user = await get_user(user_id)
    class_num = (user or {}).get("class")
    try:
        async with asyncio.timeout(45):
            topics = await textbook_recognition.recognize_toc(image)
    except (LLMError, TimeoutError):
        await _send_or_edit(
            update, context, "Распознавание временно недоступно. Пришли фото оглавления чуть позже.", _toc_back_markup()
        )
        return BOOK_PHOTOS
    except ValueError:
        await _send_or_edit(
            update, context, "Не удалось прочитать оглавление. Пришли более чёткое фото.", _toc_back_markup()
        )
        return BOOK_PHOTOS

    try:
        async with asyncio.timeout(45):
            metadata = await textbook_recognition.recognize_textbook(
                images[0], class_num, back_image=images[1]
            )
        if not str(metadata.get("title") or "").strip() or not str(metadata.get("author") or "").strip():
            raise ValueError("Не удалось определить учебник")
    except (LLMError, TimeoutError):
        await _send_or_edit(
            update, context, "Распознавание временно недоступно. Пришли фото оглавления чуть позже.", _toc_back_markup()
        )
        return BOOK_PHOTOS
    except ValueError:
        images.clear()
        await _send_or_edit(
            update,
            context,
            "Не удалось определить учебник. Пришли чёткие фото обеих сторон обложки.",
            _toc_back_markup(),
        )
        return BOOK_PHOTOS

    titles = [topic["title"] for topic in topics]
    metadata = {**metadata, "class_num": class_num}
    for key in ("title", "author", "subject", "publisher"):
        metadata[key] = " ".join(str(metadata.get(key) or "").split())[:160]
    textbook_id, count = await _save_photo_book(user_id, metadata, titles)
    context.user_data.pop("book_cover_images", None)
    context.user_data["book_textbook_id"] = textbook_id
    context.user_data["book_topics_count"] = count
    saved_book = await textbook_crud.get_textbook(user_id, textbook_id)
    if saved_book and saved_book.get("local_path"):
        await _send_or_edit(
            update, context, f"У этого учебника уже есть PDF. В оглавлении {count} тем.", _pdf_ready_markup()
        )
        return BOOK_PDF

    await _send_or_edit(
        update, context, f"Оглавление сохранено: {count} тем. Ищу PDF этого издания.", _toc_back_markup()
    )
    candidate = await textbook_lookup.find_official_pdf(metadata, titles)
    if candidate is not None:
        data, source_url = candidate
        return await _import_pdf(update, context, metadata["title"] + ".pdf", data, source_url=source_url)

    await _send_or_edit(
        update,
        context,
        "Не удалось найти открытый PDF этого издания. Пришли PDF, чтобы бот мог читать главы. "
        "Фото оглавления уже обработано, темы сохранены в «Моих учебниках».",
        _pdf_ready_markup(),
    )
    return BOOK_PDF


async def _convert_textbook(pdf_path: Path) -> dict | None:
    """Создать <имя PDF>.md рядом с PDF; ошибка не отменяет загрузку."""
    try:
        converted = await book_to_md.convert(pdf_path, pdf_path.parent)
        generated_path = Path(str(converted.get("md_path") or ""))
        md_path = pdf_path.with_suffix(".md")
        if generated_path != md_path and generated_path.is_file():
            generated_path.replace(md_path)
        if md_path.is_file():
            converted["md_path"] = str(md_path)
        return converted
    except (OSError, RuntimeError, ValueError):
        logger.warning("Не удалось подготовить текст учебника", exc_info=True)
        return None


async def _recognize_book(textbook_id: int | None, pdf_path: Path) -> None:
    """Фоновое распознавание PDF: статус processing → ready либо error."""
    try:
        converted = await _convert_textbook(pdf_path)
        ready = bool(converted) and int(converted.get("chars") or 0) > 0
        if textbook_id is not None:
            await textbook_crud.set_status(
                textbook_id,
                textbook_crud.STATUS_READY
                if ready
                else textbook_crud.STATUS_ERROR,
            )
    except Exception:  # noqa: BLE001 — фоновая задача не должна падать молча
        logger.exception("Не удалось распознать учебник %s", textbook_id)
        if textbook_id is not None:
            try:
                await textbook_crud.set_status(
                    textbook_id, textbook_crud.STATUS_ERROR
                )
            except Exception:  # noqa: BLE001
                logger.warning("Не удалось записать статус ошибки", exc_info=True)


def _spawn(context: ContextTypes.DEFAULT_TYPE, coroutine) -> None:
    """Запустить корутину в фоне, сохранив ссылку на задачу."""
    application = getattr(context, "application", None)
    create_task = getattr(application, "create_task", None)
    if callable(create_task):
        create_task(coroutine)
        return
    task = asyncio.create_task(coroutine)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


def _book_subject(context: ContextTypes.DEFAULT_TYPE) -> str:
    subject = (
        context.user_data.get("book_subject")
        or context.user_data.get("subject")
        or ""
    )
    return " ".join(str(subject).split())


def _book_title(filename: str, subject: str) -> str:
    title = " ".join(Path(filename or "").stem.split())
    title = title or subject or "Учебник"
    return title[:120]


async def _attach_textbook(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    pdf_info: dict,
    filename: str,
) -> int:
    """Привязать сохранённый PDF к учебнику ученика."""
    user_id = update.effective_user.id
    subject = _book_subject(context)
    local_path = str(pdf_info.get("path") or "")
    title = _book_title(filename, subject)

    book = None
    existing_id = context.user_data.get("book_textbook_id")
    if existing_id is not None:
        candidate = await textbook_crud.get_textbook(user_id, int(existing_id))
        if candidate is not None and (
            not candidate.get("local_path")
            or candidate.get("local_path") == local_path
        ):
            book = candidate

    if book is None:
        for candidate in await textbook_crud.get_textbooks(user_id):
            same_file = bool(local_path) and candidate.get("local_path") == local_path
            empty_slot = (
                bool(subject)
                and candidate.get("subject") == subject
                and not candidate.get("local_path")
            )
            if same_file or empty_slot:
                book = candidate
                break

    if book is None:
        textbook_id = await textbook_crud.add_textbook(
            user_id,
            {
                "subject": subject,
                "title": title,
                "local_path": local_path,
                "found_online": False,
                "source_url": "",
            },
        )
    else:
        textbook_id = int(book["id"])
        if local_path and book.get("local_path") != local_path:
            await textbook_crud.set_textbook_path(textbook_id, local_path)

    context.user_data["book_textbook_id"] = textbook_id
    return textbook_id


async def handle_book_document(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    """Скачать документ Telegram, сохранить PDF и сообщить статус распознавания."""
    if not is_admin(update.effective_user.id):
        # Ученик не может создавать учебники даже прямой отправкой PDF.
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=BOOK_ADMIN_ONLY_TEXT,
            reply_markup=_markup(
                [[InlineKeyboardButton("Назад", callback_data="settings_menu")]]
            ),
        )
        from config.states import SETTINGS

        return SETTINGS
    document = update.effective_message.document
    if document is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=BOOK_PDF_TEXT,
            reply_markup=_back_markup(),
        )
        return BOOK_PDF

    file_size = int(getattr(document, "file_size", None) or 0)
    if file_size > TELEGRAM_FILE_LIMIT:
        # Bot API всё равно не отдаст такой файл: не тратим попытку скачивания.
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=BOOK_PDF_TOO_LARGE_TEXT,
            reply_markup=_limit_markup(),
        )
        return BOOK_PDF

    filename = document.file_name or "textbook.pdf"
    data = b""
    try:
        telegram_file = await document.get_file()
        data = bytes(await telegram_file.download_as_bytearray())
    except (OSError, TelegramError):
        logger.warning("Не удалось скачать PDF", exc_info=True)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Не удалось скачать или записать PDF. Попробуй ещё раз.",
            reply_markup=_back_markup(),
        )
        return BOOK_PDF

    return await _import_pdf(update, context, filename, data)


async def _import_pdf(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    filename: str,
    data: bytes,
    *,
    source_url: str = "",
):
    """Импортировать загруженный учеником или найденный PDF."""
    if len(data) > TELEGRAM_FILE_LIMIT:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=BOOK_PDF_TOO_LARGE_TEXT,
            reply_markup=_limit_markup(),
        )
        return BOOK_PDF

    # Файл приходит от ребёнка: до сохранения проверяем, что это обычный
    # учебник, а не повреждённый документ со скриптами или вложениями.
    try:
        verdict = await asyncio.to_thread(validate_pdf_bytes, data)
    except Exception:  # noqa: BLE001 — проверка не должна ронять обработчик
        logger.warning("Проверка PDF завершилась ошибкой; размер %d байт", len(data))
        verdict = {"ok": False, "reason": UNCHECKED_REASON}
    if not verdict.get("ok"):
        reason = str(verdict.get("reason") or UNCHECKED_REASON)
        # В лог — только причина и размер: без имени файла и содержимого.
        logger.warning("PDF не принят: %s; размер %d байт", reason, len(data))
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=BOOK_PDF_REJECTED_TEXT.format(reason=reason),
            reply_markup=_limit_markup(),
        )
        return BOOK_PDF

    try:
        result = await save_pdf(update.effective_user.id, filename, data)
    except ValueError as error:
        if len(data) > TELEGRAM_FILE_LIMIT:
            text, markup = BOOK_PDF_TOO_LARGE_TEXT, _limit_markup()
        else:
            text, markup = f"Не удалось сохранить PDF: {error}", _back_markup()
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=text,
            reply_markup=markup,
        )
        return BOOK_PDF
    except (OSError, TelegramError):
        logger.warning("Не удалось записать PDF", exc_info=True)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Не удалось скачать или записать PDF. Попробуй ещё раз.",
            reply_markup=_back_markup(),
        )
        return BOOK_PDF

    context.user_data["book_pdf"] = result
    context.user_data["book_filename"] = filename
    context.user_data.pop("book_topics_count", None)

    pdf_path = Path(result["path"])
    pages = int(result.get("pages") or 0)
    text_pages = int(result.get("text_pages") or 0)

    textbook_id: int | None = None
    if pdf_path.is_file():
        # Учебник попадает в «Мои учебники» только вместе с реальным файлом.
        await textbook_crud.ensure_tables()
        try:
            textbook_id = await _attach_textbook(
                update, context, result, filename
            )
        except Exception:  # noqa: BLE001 — файл уже сохранён, это главное
            logger.exception("Не удалось сохранить учебник в базу")

    toc_status = ""
    if textbook_id is not None:
        if source_url:
            await textbook_crud.set_online_source(update.effective_user.id, textbook_id, source_url)
            toc_status = "PDF найден в официальном источнике. "
        topics = await textbook_crud.get_topics(textbook_id)
        count = len(topics)
        if not topics:
            try:
                titles = await textbook_recognition.read_pdf_toc(pdf_path)
            except (OSError, RuntimeError, ValueError):
                logger.warning("Не удалось прочитать оглавление PDF", exc_info=True)
                titles = []
            if titles:
                count = await textbook_crud.append_topics(textbook_id, titles)
        context.user_data["book_topics_count"] = count
        toc_status += (
            f"Оглавление готово: {count} тем."
            if count
            else "Оглавление не найдено. Пришли фото оглавления из бумажного учебника."
        )

    if text_pages == 0:
        # Текстового слоя нет вовсе: просим подождать и распознаём в фоне.
        if textbook_id is not None:
            await textbook_crud.set_status(
                textbook_id, textbook_crud.STATUS_PROCESSING
            )
        _spawn(context, _recognize_book(textbook_id, pdf_path))
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"{BOOK_RECOGNIZING_TEXT}\n\n{toc_status}".strip(),
            reply_markup=_pdf_ready_markup(),
        )
        return BOOK_PDF

    if text_pages == pages:
        converted = await _convert_textbook(pdf_path)
        if textbook_id is not None:
            await textbook_crud.set_status(
                textbook_id, textbook_crud.STATUS_READY
            )
        if converted is not None:
            text = f"Учебник сохранён: {pages} страниц; текст готов."
        else:
            text = (
                f"Учебник сохранён: {pages} страниц; "
                "текст будет подготовлен при выборе темы."
            )
    else:
        if textbook_id is not None:
            await textbook_crud.set_status(
                textbook_id, textbook_crud.STATUS_PROCESSING
            )
        _spawn(context, _recognize_book(textbook_id, pdf_path))
        text = (
            f"Учебник сохранён: {pages} страниц; текст распознаётся.\n"
            "Распознаю страницы без текста, это займёт время. "
            "Статус — в «Мои учебники»."
        )

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=f"{text}\n\n{toc_status}".strip(),
        reply_markup=_pdf_ready_markup(),
    )
    return BOOK_PDF


async def upload_toc_prompt(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    """Принять фото оглавления из карточки книги или после импорта PDF."""
    if not is_admin(update.effective_user.id):
        await _send_or_edit(
            update,
            context,
            BOOK_ADMIN_ONLY_TEXT,
            _markup(
                [[InlineKeyboardButton("Назад", callback_data="settings_menu")]]
            ),
        )
        from config.states import SETTINGS

        return SETTINGS
    query = update.callback_query
    data = getattr(query, "data", None)
    text = BOOK_TOC_TEXT
    if isinstance(data, str) and data.startswith("book_toc:"):
        textbook_id = _callback_id(data, "book_toc:")
        book = (
            await textbook_crud.get_textbook(update.effective_user.id, textbook_id)
            if textbook_id is not None
            else None
        )
        if book is None:
            await safe_answer(query, "Этот учебник недоступен для загрузки оглавления.", show_alert=True)
            return
        _clear_upload(context)
        context.user_data["book_textbook_id"] = textbook_id
        text = f"Учебник «{_short(book['title'], 120)}».\n\n{text}"
    await _send_or_edit(update, context, text, _toc_back_markup())
    return BOOK_TOC


async def _textbook_for_topics(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Найти учебник по предмету либо создать его и привязать локальный PDF."""
    user_id = update.effective_user.id
    subject = _book_subject(context)
    pdf_info = context.user_data.get("book_pdf") or {}
    local_path = str(pdf_info.get("path") or "")

    textbook_id = context.user_data.get("book_textbook_id")
    if textbook_id is not None:
        return int(textbook_id)

    textbook = await textbook_crud.get_textbook_by_subject(user_id, subject)
    if textbook is None:
        filename = str(context.user_data.get("book_filename") or "")
        title = Path(filename).stem or subject or "Учебник"
        textbook_id = await textbook_crud.add_textbook(
            user_id,
            {
                "subject": subject,
                "title": title,
                "local_path": local_path,
                "found_online": False,
                "source_url": "",
            },
        )
    else:
        textbook_id = int(textbook["id"])
        if local_path and textbook.get("local_path") != local_path:
            await textbook_crud.set_textbook_path(textbook_id, local_path)

    context.user_data["book_textbook_id"] = textbook_id
    return textbook_id


async def handle_toc_photo(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    """Распознать фото оглавления и сохранить темы текущего учебника."""
    if not is_admin(update.effective_user.id):
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=BOOK_ADMIN_ONLY_TEXT,
            reply_markup=_markup(
                [[InlineKeyboardButton("Назад", callback_data="settings_menu")]]
            ),
        )
        from config.states import SETTINGS

        return SETTINGS
    if not context.user_data.get("book_textbook_id") and not context.user_data.get("book_pdf"):
        await _send_or_edit(update, context, BOOK_PDF_TEXT, _back_markup())
        return BOOK_PDF

    try:
        image_data_url = await _photo_data_url(update)
        async with asyncio.timeout(45):
            topics = await textbook_recognition.recognize_toc(image_data_url)
    except (LLMError, TimeoutError):
        await _send_or_edit(
            update, context, "Распознавание временно недоступно. Пришли фото оглавления чуть позже.", _toc_back_markup()
        )
        return BOOK_TOC
    except (IndexError, OSError, TelegramError, ValueError):
        await _send_or_edit(
            update, context, "Не удалось прочитать оглавление. Пришли более чёткое фото.", _toc_back_markup()
        )
        return BOOK_TOC

    await textbook_crud.ensure_tables()
    textbook_id = await _textbook_for_topics(update, context)
    titles = [str(topic["title"]) for topic in topics]
    count = await textbook_crud.append_topics(textbook_id, titles)
    context.user_data["book_topics_count"] = count

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=f"Оглавление сохранено: {count} тем.",
        reply_markup=_toc_ready_markup(),
    )
    return BOOK_TOC


def _short(text: object, limit: int = 60) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


async def _book_list_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Текст и клавиатура экрана «Мои учебники»."""
    can_manage = is_admin(user_id)
    books = await list_user_books(user_id, include_pending=True)
    if not books:
        rows: list[list[InlineKeyboardButton]] = []
        if can_manage:
            rows.append(
                [
                    InlineKeyboardButton(
                        "Загрузить учебник", callback_data="book_start"
                    )
                ]
            )
        rows.append([InlineKeyboardButton("Назад", callback_data="settings_menu")])
        return BOOK_LIST_EMPTY_TEXT, _markup(rows)

    lines = ["📚 Мои учебники", ""]
    rows = []
    for number, book in enumerate(books, start=1):
        subject = _short(book["subject"], 40) or "Без предмета"
        title = _short(book["title"], 60) or "Без названия"
        lines.append(f"{number}. {subject} — {title}")
        details = [book["size_text"], book["date_text"], book["status_text"]]
        if book["local_path"] and not book["exists"]:
            details.append("файл не найден")
        if not book["local_path"]:
            rows.append([
                InlineKeyboardButton(f"Добавить PDF к учебнику {number}", callback_data=f"book_attach:{book['id']}")
            ])
        lines.append("   " + " · ".join(detail for detail in details if detail))
        if can_manage:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"Удалить {number}: {str(book.get('subject') or 'учебник')[:18]}",
                        callback_data=f"book_del:{book['id']}",
                    )
                ]
            )
    rows.append([InlineKeyboardButton("Обновить", callback_data="book_list")])
    if can_manage:
        rows.append(
            [InlineKeyboardButton("Загрузить ещё", callback_data="book_start")]
        )
    rows.append([InlineKeyboardButton("Назад", callback_data="settings_menu")])
    return "\n".join(lines), _markup(rows)


def _callback_id(data: str | None, prefix: str) -> int | None:
    raw = str(data or "")
    if not raw.startswith(prefix):
        return None
    try:
        return int(raw[len(prefix) :])
    except ValueError:
        return None


async def show_my_books(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Показать список загруженных PDF ученика."""
    text, markup = await _book_list_view(update.effective_user.id)
    await _send_or_edit(update, context, text, markup)
    return BOOK_PDF


async def attach_book_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Продолжить загрузку PDF для книги, сохранённой по фото."""
    query = update.callback_query
    textbook_id = _callback_id(getattr(query, "data", None), "book_attach:")
    book = await textbook_crud.get_textbook(update.effective_user.id, textbook_id) if textbook_id else None
    if not book or book.get("local_path") or not await textbook_crud.get_topics(textbook_id):
        return await show_my_books(update, context)
    _clear_upload(context)
    context.user_data["book_textbook_id"] = textbook_id
    await _send_or_edit(
        update,
        context,
        f"Пришли PDF учебника «{_short(book['title'], 120)}». Фото оглавления уже сохранено.\n{BOOK_PDF_LIMIT_TEXT}",
        _pdf_ready_markup(),
    )
    return BOOK_PDF


async def confirm_book_delete(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    """Спросить подтверждение удаления учебника (только для администратора)."""
    query = update.callback_query
    await safe_answer(query)
    user_id = update.effective_user.id
    if not is_admin(user_id):
        text, markup = await _book_list_view(user_id)
        await safe_edit(
            query,
            text=f"{BOOK_ADMIN_ONLY_TEXT}\n\n{text}",
            reply_markup=markup,
        )
        return BOOK_PDF
    textbook_id = _callback_id(query.data, "book_del:")
    book = (
        await textbook_crud.get_textbook(user_id, textbook_id)
        if textbook_id is not None
        else None
    )

    if book is None:
        text, markup = await _book_list_view(user_id)
        await safe_edit(
            query,
            text=f"Учебник не найден.\n\n{text}",
            reply_markup=markup,
        )
        return BOOK_PDF

    title = _short(book.get("title") or "Без названия", 80)
    topics = await textbook_crud.get_topics(textbook_id)
    text = (
        f"Удалить учебник «{title}»?\n\n"
        f"Будут удалены PDF-файл, темы ({len(topics)}) и прогресс по ним. "
        "Это действие нельзя отменить."
    )
    markup = _markup(
        [
            [
                InlineKeyboardButton(
                    "Да, удалить", callback_data=f"book_del_yes:{textbook_id}"
                )
            ],
            [InlineKeyboardButton("Отмена", callback_data="book_del_cancel")],
        ]
    )
    await safe_edit(query, text=text, reply_markup=markup)
    return BOOK_PDF


async def delete_book(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Удалить учебник ученика: файлы, запись, темы и прогресс."""
    query = update.callback_query
    await safe_answer(query)
    user_id = update.effective_user.id
    if not is_admin(user_id):
        text, markup = await _book_list_view(user_id)
        await safe_edit(
            query,
            text=f"{BOOK_ADMIN_ONLY_TEXT}\n\n{text}",
            reply_markup=markup,
        )
        return BOOK_PDF
    textbook_id = _callback_id(query.data, "book_del_yes:")

    note = "Учебник не найден или уже удалён."
    if textbook_id is not None:
        book = await textbook_crud.get_textbook(user_id, textbook_id)
        files_removed = await delete_book_files(user_id, textbook_id)
        deleted = await textbook_crud.delete_textbook(user_id, textbook_id)
        if deleted:
            title = _short((book or {}).get("title") or "", 80)
            note = f"Учебник «{title}» удалён." if title else "Учебник удалён."
            if not files_removed:
                logger.warning("Файлы учебника %s не были удалены", textbook_id)

    text, markup = await _book_list_view(user_id)
    await safe_edit(
        query,
        text=f"{note}\n\n{text}",
        reply_markup=markup,
    )
    return BOOK_PDF


async def cancel_book_delete(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    """Вернуться к списку без удаления."""
    await show_my_books(update, context)
    return BOOK_PDF


async def book_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Завершить настройку и вернуться в «Настройки»."""
    _clear_upload(context)
    from handlers.main_menu_handlers import settings

    return await settings(update, context)
