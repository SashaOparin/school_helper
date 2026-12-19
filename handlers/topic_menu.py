"""Выбор темы учебника и запуск одного из четырёх режимов.

Поток: «Над чем поработаем сегодня?» → предмет по расписанию →
непройденные темы учебника (отдельно — пройденные) → выбор режима
(викторина, контрольная, ассистент, краткий пересказ главы) → существующий
обработчик.

Модуль не дублирует логику режимов: он только подкладывает выбранную тему в
`context.user_data["topic_title"]` и вызывает уже готовый обработчик.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sys
from datetime import date, timedelta
from pathlib import Path

import aiosqlite
from PIL import Image
from telegram import InaccessibleMessage, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from config.settings import is_admin
from config.states import GPT, MAIN_MENU
from db.schedule_crud import get_schedule_item_by_id, get_schedule_items
from db.textbook_crud import (
    get_textbook_by_subject,
    get_textbooks,
    get_topics_with_progress,
    set_topic_status,
)
from db.users_crud import get_first_name, get_user
from handlers.nav import MODE, SUBJECTS, TOPIC, TOPICS, push
from handlers.ui import clear_screen_photos, safe_answer, safe_edit
from handlers.victorina_handlers import (
    LLM_ERROR_TEXT,
    LLM_TIMEOUT_SECONDS,
    bounded_context,
    llm_deadline,
    llm_error_markup,
    mode_retry_callback,
    victor_asver,
    wait_for_llm,
)
from handlers.trening_handlers import hp_kontrol
from services import llm, summary_cache
from services.topic_context import get_chapter_excerpt, get_full_chapter, get_topic_context

logger = logging.getLogger(__name__)

# Псевдоним: экран правится через общий хелпер, а точка подмены — здесь.
_safe_edit = safe_edit

_MISSING = object()


def _user_id(update: Update) -> int | None:
    """ID ученика из update; None, если пользователя в update нет."""
    user = getattr(update, "effective_user", None)
    if user is None:
        user = getattr(getattr(update, "callback_query", None), "from_user", None)
    user_id = getattr(user, "id", None)
    return user_id if isinstance(user_id, int) else None


def _chat_id(update: Update) -> int | None:
    """Куда показать экран: чат update → чат сообщения → личка ученика."""
    chat_id = getattr(getattr(update, "effective_chat", None), "id", None)
    if isinstance(chat_id, int):
        return chat_id
    message = getattr(getattr(update, "callback_query", None), "message", None)
    chat_id = getattr(message, "chat_id", None)
    if not isinstance(chat_id, int):
        # У InaccessibleMessage есть только message.chat.id.
        chat_id = getattr(getattr(message, "chat", None), "id", None)
    if isinstance(chat_id, int):
        return chat_id
    return _user_id(update)


def _editable(query) -> bool:
    """Можно ли править сообщение под кнопкой.

    Для старых сообщений Telegram присылает ``message=None`` или
    :class:`~telegram.InaccessibleMessage`; ``query.edit_message_text`` в этом
    случае поднимает ``TypeError: Cannot edit an inaccessible message``.
    """
    if query is None:
        return False
    if getattr(query, "inline_message_id", None):
        # Inline-сообщение правится по id — нового чата у нас нет.
        return True
    message = getattr(query, "message", _MISSING)
    if message is _MISSING:
        # Объект без атрибута message (фейк в тестах) — ведём себя как раньше.
        return True
    if message is None:
        return False
    return not isinstance(message, InaccessibleMessage)


def _callback_tail(update: Update, prefix: str) -> str | None:
    """Числовой хвост callback вида ``prefix:123``; None, если он битый."""
    data = getattr(getattr(update, "callback_query", None), "data", None)
    if not isinstance(data, str):
        return None
    head, sep, tail = data.partition(":")
    if not sep or head != prefix or not tail.isascii() or not tail.isdigit():
        return None
    return tail


def _user_data(context: ContextTypes.DEFAULT_TYPE) -> dict:
    """user_data может быть None у update без пользователя."""
    data = getattr(context, "user_data", None)
    return data if isinstance(data, dict) else {}


def _topic_textbook_id(topic: dict, context: ContextTypes.DEFAULT_TYPE):
    """ID учебника из строки темы; старый user_data — только fallback."""
    if "textbook_id" in topic:
        return topic["textbook_id"]
    return _user_data(context).get("topic_textbook_id")


async def _send_fresh(
    update: Update, context: ContextTypes.DEFAULT_TYPE, text, reply_markup=None
):
    """Показать экран новым сообщением; без chat_id — только запись в лог."""
    chat_id = _chat_id(update)
    bot = getattr(context, "bot", None)
    if chat_id is None or bot is None:
        logger.warning("Экран не показан: в update нет ни чата, ни пользователя")
        return None
    try:
        return await bot.send_message(chat_id, text, reply_markup=reply_markup)
    except Exception:  # noqa: BLE001 — экран важнее, но падать нельзя
        logger.warning("Не удалось отправить экран новым сообщением", exc_info=True)
        return None


async def _send(update: Update, context: ContextTypes.DEFAULT_TYPE, text, reply_markup=None):
    """Показать экран: правим сообщение под кнопкой, иначе шлём новое.

    Если сообщение под кнопкой недоступно (старое или удалённое), правка
    падает TypeError — тогда экран уходит новым сообщением, а не исключением.
    """
    query = getattr(update, "callback_query", None)
    if _editable(query):
        try:
            await _safe_edit(query, text, reply_markup=reply_markup)
            return None
        except (TypeError, AttributeError) as error:
            logger.warning(
                "Сообщение под кнопкой недоступно (%s) — показываю новым", error
            )
    return await _send_fresh(update, context, text, reply_markup=reply_markup)


PAGE_SIZE = 6
HOMEWORK_LIMIT = 200
NO_TEXTBOOK_TEXT = "Учебник по предмету не загружен."
NO_TOC_TEXT = "У учебника «{title}» пока нет оглавления."

# Пересказ короткий, но не фиксированный: размер зависит от объёма главы.
#: (порог объёма главы в символах, целевой размер пересказа в символах)
SUMMARY_TARGETS = (
    (3_000, 600),
    (8_000, 900),
    (16_000, 1_400),
    (30_000, 1_900),
)
SUMMARY_TARGET_MAX = 2_400


def summary_target(chapter_chars: int) -> int:
    """Сколько символов просить у модели для главы такого объёма.

    Маленький параграф не требует 900 символов, а глава на 6 страниц в 900
    не помещается: пересказ масштабируется вместе с главой.
    """
    for threshold, target in SUMMARY_TARGETS:
        if chapter_chars <= threshold:
            return target
    return SUMMARY_TARGET_MAX


def summary_max_tokens(target: int) -> int:
    """Лимит токенов под целевой размер: ответ плюс reasoning модели."""
    return max(900, target // 2 + 700)


SUMMARY_SYSTEM = (
    "Ты помогаешь школьнику повторить главу учебника. "
    "Перескажи главу связным текстом, укладываясь в {limit} символов. "
    "Не оформляй ответ маркированным или нумерованным списком: это несколько "
    "связных абзацев. Главное — определения, формулы, единицы измерения "
    "и разобранные примеры; если всё не влезает, сжимай формулировки, "
    "а не выбрасывай смысл. Последнее предложение должно быть законченным. "
    "Без вводных фраз. Опирайся только на текст главы. "
    "Формулы пиши только в читаемом виде Unicode (ρ = m / V, F = m · a, м/с²), без LaTeX-команд и без символов $."
)
NO_CHAPTER_TEXT = "Не нашёл текст главы в учебнике"
SUMMARY_ERROR_TEXT = "Не удалось подготовить пересказ. Попробуйте ещё раз."
SUMMARY_MESSAGE_LIMIT = 3500

SUMMARY_CHAR_LIMIT = 900

# Кнопка «Показать главу полностью»: только текст учебника, без модели.
# 3800 символов — запас к лимиту Telegram в 4096.
FULL_CHAPTER_LIMIT = 60000
FULL_CHAPTER_PART_CHARS = 3800
FULL_CHAPTER_TIMEOUT_SECONDS = 120
# Картинки главы: не больше 10 за вызов и не больше 5 МБ каждая.
MAX_IMAGES = 10
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_PHOTO_CAPTION = 1000
FULL_CHAPTER_ERROR_TEXT = (
    "Не удалось прочитать главу: учебник не ответил вовремя. "
    "Попробуйте открыть главу ещё раз."
)
# get_topic_context уходит в модель, если глава длиннее max_chars: он делает
# конспект. Кнопка «полностью» обязана обойтись без модели, поэтому читаем
# без лимита, а 60 000 символов отрезаем сами — по границе слова.
_FULL_CHAPTER_READ_LIMIT = sys.maxsize


def _fit_summary(text: str, limit: int = SUMMARY_CHAR_LIMIT) -> str:
    """Обрезать пересказ по границе предложения, чтобы влезть в лимит."""
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    for sep in (". ", "! ", "? ", "\n"):
        pos = cut.rfind(sep)
        if pos > limit * 0.6:
            return cut[: pos + 1].strip()
    return cut.rstrip()




def _homework_preview(value, limit: int = HOMEWORK_LIMIT) -> str:
    """Сжать описание предмета в одну строку не длиннее limit символов."""
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


async def _student_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str:
    """Имя ученика для обращения: из сеанса или из базы; пусто — без имени."""
    name = _user_data(context).get("first_name")
    if name:
        return name
    user_id = _user_id(update)
    if user_id is None:
        return ""
    name = await get_first_name(user_id)
    if name:
        context.user_data["first_name"] = name
    return name


def _callback_subject_id(data, prefix: str) -> int | None:
    """Достать ID предмета из callback вида prefix:123."""
    if not isinstance(data, str) or not data.startswith(f"{prefix}:"):
        return None
    id_text = data.split(":", 1)[1]
    if not id_text.isascii() or not id_text.isdigit():
        return None
    subject_id = int(id_text)
    if subject_id < 1 or subject_id > 9_223_372_036_854_775_807:
        return None
    return subject_id



WEEKDAYS = (
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
)
ENGLISH_WEEKDAYS = {
    "monday": "понедельник",
    "tuesday": "вторник",
    "wednesday": "среда",
    "thursday": "четверг",
    "friday": "пятница",
    "saturday": "суббота",
    "sunday": "воскресенье",
}


def _subject_key(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


def _day_name(offset: int) -> str:
    try:
        offset = int(offset)
    except (TypeError, ValueError):
        offset = 0
    return WEEKDAYS[(date.today() + timedelta(days=offset)).weekday()]


def _day_date(offset: int) -> str:
    """Дата через offset дней в виде ДД.ММ.ГГГГ — для подсказки на кнопках дня."""
    return (date.today() + timedelta(days=int(offset))).strftime("%d.%m.%Y")


def _scheduled_matches(
    textbooks: list[dict], schedule: list[dict], day_offset: int | None
) -> list[dict]:
    """Только те учебники, чей предмет есть в расписании выбранного дня."""
    selected_day = _day_name(day_offset) if day_offset is not None else None
    books_by_subject = {
        _subject_key(book.get("subject")): book
        for book in textbooks
        if isinstance(book, dict)
    }
    result = []
    seen = set()
    for lesson in schedule:
        if not isinstance(lesson, dict):
            continue
        lesson_day = _subject_key(lesson.get("day"))
        lesson_day = ENGLISH_WEEKDAYS.get(lesson_day, lesson_day)
        if selected_day is not None and lesson_day != selected_day:
            continue
        subject = _subject_key(lesson.get("subject"))
        if subject and subject in books_by_subject and subject not in seen:
            result.append(books_by_subject[subject])
            seen.add(subject)
    return result


def _scheduled_textbooks(
    textbooks: list[dict], schedule: list[dict], day_offset: int | None
) -> list[dict]:
    """Учебники для выбранного дня; None — все учебники без учёта дней.

    Для None сначала идут предметы расписания (в его порядке), затем
    остальные загруженные учебники: «Все предметы» показывает всё, что есть,
    а не только то, что успело попасть в расписание.
    """
    result = _scheduled_matches(textbooks, schedule, day_offset)
    if day_offset is None:
        # Расписание закончилось — добавляем учебники, которых в нём нет.
        for book in textbooks:
            if isinstance(book, dict) and book not in result:
                result.append(book)
    return result


async def _user_textbooks(user_id: int) -> list[dict]:
    """Учебники ученика, свежие сверху."""
    items = await get_textbooks(user_id)
    return sorted(items, key=lambda t: t.get("id", 0), reverse=True)


async def show_legacy_topics(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«Список тем (§)»: прежние карточки параграфов без трёхуровневой навигации."""
    query = getattr(update, "callback_query", None)
    await safe_answer(query)
    user_id = _user_id(update)
    tail = _callback_tail(update, "legacytopics")
    if user_id is None or tail is None:
        return await open_topics(update, context)
    books = _user_data(context).get("topic_textbooks") or await get_textbooks(user_id)
    if not isinstance(books, list):
        books = []
    textbook = next(
        (book for book in books if isinstance(book, dict) and book.get("id") == int(tail)),
        None,
    )
    if textbook is None:
        return await open_topics(update, context)
    return await _show_textbook_topics(update, context, textbook, use_toc=False)


async def _render_subjects(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    textbooks: list[dict],
    schedule: list[dict],
    day_offset: int | None = 1,
):
    """Показать предметы на выбранный день, не создавая новое сообщение."""
    if not isinstance(textbooks, list):
        textbooks = []
    if not isinstance(schedule, list):
        schedule = []
    lessons = [row for row in schedule if isinstance(row, dict)]
    # Шаг дня нужен только тогда, когда расписание даёт хотя бы один учебник.
    # Иначе «Завтра/Послезавтра» — пустой выбор без единого предмета.
    day_step = bool(lessons) and bool(
        _scheduled_matches(textbooks, lessons, None)
    )
    note = ""
    if day_step:
        books = _scheduled_textbooks(textbooks, lessons, day_offset)
        if not books:
            # День без уроков (или без учебников): показываем всё, что есть.
            books = textbooks
            note = (
                "На этот день по расписанию учебников нет — "
                "показаны все загруженные."
            )
        push(update, context, SUBJECTS, day_offset=day_offset)
    else:
        books = textbooks
        if lessons:
            note = "По расписанию учебников нет — показаны все загруженные."
        # Дня нет — и стек навигации не должен возвращать к нему.
        push(update, context, SUBJECTS, day_offset=None)
    keyboard = []
    for book in books:
        book_id = book.get("id") if isinstance(book, dict) else None
        if book_id is None:
            continue
        title = book.get("subject") or book.get("title") or "Без предмета"
        book_title = str(book.get("title") or "")
        part_match = re.search(r"Часть\s*(\d+)", book_title)
        if part_match:
            title = f"{title} (ч. {part_match.group(1)})"
        author = str(book.get("author") or "").strip()
        if author:
            title = f"{title} · {author}"
        keyboard.append(
            [
                InlineKeyboardButton(
                    str(title)[:60],
                    callback_data=f"tsubj:{book_id}",
                )
            ]
        )
    if day_step:
        keyboard.append(
            [
                InlineKeyboardButton("Завтра", callback_data="tday:1"),
                InlineKeyboardButton("Послезавтра", callback_data="tday:2"),
            ]
        )
        keyboard.append(
            [InlineKeyboardButton("Все предметы", callback_data="tday:all")]
        )
    keyboard.append([InlineKeyboardButton("В меню", callback_data="main_menu")])

    name = await _student_name(update, context)
    question = (
        f"{name}, над чем поработаем сегодня?"
        if name
        else "Над чем поработаем сегодня?"
    )
    text = f"{question}\n"
    if day_step:
        text += (
            f"Завтра — предметы по расписанию на {_day_date(1)}; "
            f"Послезавтра — на {_day_date(2)}; "
            "Все предметы — без учёта расписания.\n"
        )
    if note:
        text += f"{note}\n"
    text += "Выберите предмет:"
    markup = InlineKeyboardMarkup(keyboard)
    await _send(update, context, text, reply_markup=markup)
    return MAIN_MENU


async def _ensure_class(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Восстановить класс ученика после рестарта, когда user_data пуст.

    ``class_user`` нужен режимам викторины и контрольной; без него
    ``hp_kontrol`` падает на прямом обращении к ключу, а викторина уходит
    в модель с «None класс».
    """
    if _user_data(context).get("class_user"):
        return
    user_id = _user_id(update)
    if user_id is None:
        return
    try:
        user = await get_user(user_id)
    except Exception:  # noqa: BLE001 — навигация не должна падать из-за БД
        logger.warning("Не удалось прочитать класс ученика", exc_info=True)
        return
    class_num = (user or {}).get("class") if isinstance(user, dict) else None
    if class_num:
        context.user_data["class_user"] = class_num


async def open_topics(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Экран «Над чем поработаем сегодня?» — предметы с учебниками."""
    query = getattr(update, "callback_query", None)
    if query:
        await safe_answer(query)

    user_id = _user_id(update)
    if user_id is None:
        logger.warning("open_topics без пользователя: показывать некому")
        return MAIN_MENU
    await _ensure_class(update, context)
    textbooks = await _user_textbooks(user_id)
    if not textbooks:
        push(update, context, SUBJECTS, day_offset=None)
        if is_admin(user_id):
            text = (
                "Учебник пока не загружен.\n"
                "Загрузите учебник в PDF, чтобы открыть его темы."
            )
            markup = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("Загрузить учебник", callback_data="book_start")],
                    [InlineKeyboardButton("В меню", callback_data="main_menu")],
                ]
            )
        else:
            text = "Учебники ещё не добавлены. Их добавит администратор."
            markup = InlineKeyboardMarkup(
                [[InlineKeyboardButton("В меню", callback_data="main_menu")]]
            )
        await _send(update, context, text, reply_markup=markup)
        return MAIN_MENU

    context.user_data["topic_textbooks"] = textbooks
    schedule = await get_schedule_items(user_id)
    context.user_data["topic_schedule"] = schedule
    return await _render_subjects(update, context, textbooks, schedule, day_offset=1)


async def select_day(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Переключить предметы между завтра, послезавтра и всем расписанием."""
    query = getattr(update, "callback_query", None)
    await safe_answer(query)
    data = getattr(query, "data", None)
    value = data.partition(":")[2] if isinstance(data, str) and data.startswith("tday:") else ""
    if value == "all":
        day_offset = None
    elif value.isascii() and value.isdigit():
        day_offset = int(value)
    else:
        day_offset = 1
    if day_offset not in (None, 1, 2):
        day_offset = 1
    return await _render_subjects(
        update,
        context,
        _user_data(context).get("topic_textbooks"),
        _user_data(context).get("topic_schedule"),
        day_offset=day_offset,
    )


async def select_subject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Загрузить темы выбранного учебника и показать непройденные."""
    query = getattr(update, "callback_query", None)
    await safe_answer(query)
    user_id = _user_id(update)
    if user_id is None:
        logger.warning("select_subject без пользователя: показывать некому")
        return MAIN_MENU
    tail = _callback_tail(update, "tsubj")
    if tail is None:
        return await open_topics(update, context)
    textbook_id = int(tail)
    books = _user_data(context).get("topic_textbooks") or await get_textbooks(
        user_id
    )
    if not isinstance(books, list):
        books = []
    textbook = next(
        (
            book
            for book in books
            if isinstance(book, dict) and book.get("id") == textbook_id
        ),
        None,
    )
    if textbook is None:
        return await open_topics(update, context)

    # Домашка относится к предмету, а не к предыдущему учебнику.
    context.user_data["topic_homework"] = ""
    context.user_data["topic_homework_subject_id"] = None
    return await _show_textbook_topics(update, context, textbook)


async def _show_textbook_topics(
    update: Update, context: ContextTypes.DEFAULT_TYPE, textbook: dict, use_toc: bool = True
):
    """Показать темы учебника; без оглавления — объяснить, что делать."""
    user_id = _user_id(update)
    textbook_id = textbook.get("id")
    if user_id is None or textbook_id is None:
        logger.warning("Нет ученика или учебника: показываю предметы")
        return await open_topics(update, context)
    textbook_id = int(textbook_id)
    # Меню книги — её собственное оглавление; строки открывают обычную карточку.
    from handlers.toc_menu import has_structure, open_flat

    try:
        if await has_structure(textbook_id):
            return await open_flat(update, context, textbook_id)
    except Exception:  # noqa: BLE001 — структура не должна ломать темы
        logger.warning("Структура книги недоступна", exc_info=True)
    context.user_data["toc_available"] = False
    topics = await get_topics_with_progress(user_id, textbook_id)
    if not topics:
        push(update, context, TOPICS, textbook_id=textbook_id, show_done=False)
        keyboard = []
        if textbook.get("owner_user_id", textbook.get("user_id")) == user_id:
            keyboard.append(
                [InlineKeyboardButton("Загрузить оглавление", callback_data=f"book_toc:{textbook_id}")]
            )
        keyboard.extend(
            [
                [InlineKeyboardButton("К предметам", callback_data="nav_back")],
                [InlineKeyboardButton("В меню", callback_data="main_menu")],
            ]
        )
        await _send(
            update,
            context,
            NO_TOC_TEXT.format(title=textbook.get("title", "без названия")),
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return MAIN_MENU

    context.user_data["topic_all"] = topics
    context.user_data["topic_textbook_id"] = textbook_id
    context.user_data["topic_textbook"] = textbook.get("title", "")
    return await _render_topics(update, context, page=0, show_done=False)


async def open_subject_study(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Вход в учёбу по предмету из карточки расписания."""
    query = getattr(update, "callback_query", None)
    if query is not None:
        await safe_answer(query)

    subject_id = _callback_subject_id(
        getattr(query, "data", None), "subj_study"
    )
    user_id = _user_id(update)
    if user_id is None:
        logger.warning("open_subject_study без пользователя: показывать некому")
        return MAIN_MENU
    subject = (
        await get_schedule_item_by_id(user_id, subject_id)
        if subject_id is not None
        else None
    )
    if subject is None:
        await _send(
            update,
            context,
            "Этот предмет больше не найден в расписании.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("В меню", callback_data="main_menu")]]
            ),
        )
        return MAIN_MENU

    subject_name = str(subject.get("subject") or "").strip()
    homework = _homework_preview(subject.get("description"))
    context.user_data["topic_homework"] = homework
    context.user_data["topic_homework_subject_id"] = subject_id if homework else None

    textbook = (
        await get_textbook_by_subject(user_id, subject_name)
        if subject_name
        else None
    )
    if textbook is None and subject_name:
        # Название в расписании и в учебнике может отличаться регистром.
        books = await get_textbooks(user_id)
        context.user_data["topic_textbooks"] = books
        textbook = next(
            (
                book
                for book in books
                if isinstance(book, dict)
                and _subject_key(book.get("subject")) == _subject_key(subject_name)
            ),
            None,
        )
    if textbook is None:
        if is_admin(user_id):
            await _send(
                update,
                context,
                f"{NO_TEXTBOOK_TEXT}\n"
                f"По предмету «{subject_name}» загрузите PDF учебника — "
                "после этого появятся темы.",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "Загрузить учебник", callback_data="book_start"
                            )
                        ],
                        [InlineKeyboardButton("В меню", callback_data="main_menu")],
                    ]
                ),
            )
        else:
            await _send(
                update,
                context,
                f"{NO_TEXTBOOK_TEXT}\n"
                f"По предмету «{subject_name}» учебник пока не добавлен. "
                "Учебники добавляет администрация — напишите, и его добавят.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("В меню", callback_data="main_menu")]]
                ),
            )
        return MAIN_MENU

    # «К предметам» с экрана тем вернёт к выбору предметов, а не в меню.
    push(update, context, SUBJECTS, day_offset=1)
    return await _show_textbook_topics(update, context, textbook)


async def ask_homework(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«Разобрать домашку»: ассистент отвечает по описанию предмета."""
    query = update.callback_query
    if query is not None:
        await safe_answer(query)

    subject_id = _callback_subject_id(getattr(query, "data", None), "hw_ask")
    user_id = _user_id(update)
    if user_id is None:
        logger.warning("ask_homework без пользователя: показывать некому")
        return MAIN_MENU
    subject = (
        await get_schedule_item_by_id(user_id, subject_id)
        if subject_id is not None
        else None
    )
    homework = " ".join(
        str(
            (subject or {}).get("description")
            or _user_data(context).get("topic_homework")
            or ""
        ).split()
    )
    if not homework:
        return await _render_topics(update, context, page=0)

    # Тема ассистента — само домашнее задание: так вопрос сразу про него.
    context.user_data["topic_title"] = homework
    context.user_data["topic_homework"] = _homework_preview(homework)
    context.user_data["topic_homework_subject_id"] = subject_id
    push(
        update,
        context,
        MODE,
        mode="ask",
        subject_id=subject_id,
        title=homework,
    )
    await _send(
        update,
        context,
        f"Домашнее задание: {_homework_preview(homework)}\n\n"
        "Напишите вопрос по домашке — отвечу, опираясь на учебник.",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("Назад", callback_data="nav_back")],
                [InlineKeyboardButton("В меню", callback_data="main_menu")],
            ]
        ),
    )
    return GPT


async def _render_topics(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    page: int = 0,
    show_done: bool | None = None,
):
    """Показать страницу непройденных или пройденных тем кнопками."""
    data = _user_data(context)
    if show_done is None:
        show_done = data.get("topic_show_done", False)
    show_done = bool(show_done)
    context.user_data["topic_show_done"] = show_done
    push(
        update,
        context,
        TOPICS,
        textbook_id=data.get("topic_textbook_id"),
        show_done=show_done,
    )
    all_topics = data.get("topic_all")
    if not isinstance(all_topics, list):
        all_topics = []
    topics = [
        topic
        for topic in all_topics
        if isinstance(topic, dict) and bool(topic.get("done")) is show_done
    ]
    context.user_data["topic_list"] = topics
    max_page = max(0, (len(topics) - 1) // PAGE_SIZE)
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 0
    page = min(max(page, 0), max_page)
    start = page * PAGE_SIZE
    chunk = topics[start : start + PAGE_SIZE]

    keyboard = [
        [
            InlineKeyboardButton(
                str(topic.get("title") or "Без названия")[:60],
                callback_data=f"t:{start + i}",
            )
        ]
        for i, topic in enumerate(chunk)
    ]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀ Назад", callback_data=f"tp:{page - 1}"))
    if start + PAGE_SIZE < len(topics):
        nav.append(InlineKeyboardButton("Ещё ▶", callback_data=f"tp:{page + 1}"))
    if nav:
        keyboard.append(nav)
    if show_done:
        keyboard.append(
            [InlineKeyboardButton("К непройденным темам", callback_data="tshow:todo")]
        )
    else:
        keyboard.append(
            [InlineKeyboardButton("Пройденные темы", callback_data="tshow:done")]
        )
    homework = _homework_preview(data.get("topic_homework"))
    homework_subject_id = data.get("topic_homework_subject_id")
    if homework and homework_subject_id is not None:
        keyboard.append(
            [
                InlineKeyboardButton(
                    "Разобрать домашку",
                    callback_data=f"hw_ask:{homework_subject_id}",
                )
            ]
        )
    keyboard.append([InlineKeyboardButton("К предметам", callback_data="nav_back")])
    keyboard.append([InlineKeyboardButton("В меню", callback_data="main_menu")])

    screen_name = "Пройденные темы" if show_done else "Непройденные темы"
    text = (
        f"Над чем поработаем сегодня?\n"
        f"Учебник: {data.get('topic_textbook') or '—'}\n"
        f"{screen_name}: {len(topics)}"
    )
    if homework:
        text += f"\nДомашнее задание: {homework}"
    if not topics:
        if not data.get("topic_textbook"):
            # Экран открыт кнопкой из старого сообщения после перезапуска:
            # список тем ещё не загружен, это не «всё пройдено».
            text += "\nУчебник не выбран — откройте его заново: «К предметам»."
        else:
            text += "\nСписок пуст." if show_done else "\nВсе темы пройдены."
    markup = InlineKeyboardMarkup(keyboard)

    await _send(update, context, text, reply_markup=markup)
    return MAIN_MENU


async def show_done_topics(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Отдельный экран пройденных тем для повторного прохождения."""
    await safe_answer(getattr(update, "callback_query", None))
    return await _render_topics(update, context, page=0, show_done=True)


async def show_pending_topics(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await safe_answer(getattr(update, "callback_query", None))
    return await _render_topics(update, context, page=0, show_done=False)


async def flip_page(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = getattr(update, "callback_query", None)
    await safe_answer(query)
    tail = _callback_tail(update, "tp")
    return await _render_topics(
        update, context, page=int(tail) if tail is not None else 0
    )


def _topic_keyboard(topic: dict, index: int) -> list[list[InlineKeyboardButton]]:
    """Кнопки карточки темы — одни и те же на всех книгах."""
    keyboard: list[list[InlineKeyboardButton]] = []
    if topic.get("id") is not None:
        keyboard.append(
            [
                InlineKeyboardButton(
                    "✓ Уже прошёл — скрыть из списка",
                    callback_data=f"tdone:{topic['id']}",
                )
            ]
        )
    keyboard.extend(
        [
            [InlineKeyboardButton("Викторина", callback_data=f"mode:quiz:{index}")],
            [InlineKeyboardButton("Подготовиться к контрольной", callback_data=f"mode:ktrl:{index}")],
            [InlineKeyboardButton("Спросить у Ассистента", callback_data=f"mode:ask:{index}")],
            [InlineKeyboardButton("Пересказать кратко главу", callback_data=f"mode:sum:{index}")],
            [InlineKeyboardButton("Показать главу полностью", callback_data=f"full_chapter:{index}")],
            [InlineKeyboardButton("Показать главу полностью (страницами)", callback_data=f"chapterpdf:{index}")],
            [InlineKeyboardButton("Другая тема", callback_data="nav_back")],
            [InlineKeyboardButton("В меню", callback_data="main_menu")],
        ]
    )
    return keyboard


async def show_topic_screen(
    update: Update, context: ContextTypes.DEFAULT_TYPE, index: int
):
    """Экран темы: «Уже прошёл», четыре режима и возврат к списку тем."""
    await _ensure_class(update, context)
    topics = _user_data(context).get("topic_list")
    if not isinstance(topics, list) or not topics:
        # Список тем потерян (рестарт, старый callback) — начинаем с предметов.
        logger.info("Список тем пуст — показываю предметы")
        return await open_topics(update, context)
    try:
        index = int(index)
    except (TypeError, ValueError):
        index = 0
    if not 0 <= index < len(topics):
        return await _render_topics(update, context, page=0)

    topic = topics[index]
    if not isinstance(topic, dict):
        return await _render_topics(update, context, page=0)
    title = str(topic.get("title") or "Без названия")
    context.user_data["topic_title"] = title
    context.user_data["topic_id"] = topic.get("id")
    push(
        update,
        context,
        TOPIC,
        topic_index=index,
        topic_id=topic.get("id"),
        title=title,
    )

    keyboard = _topic_keyboard(topic, index)
    name = await _student_name(update, context)
    question = (
        f"{name}, над чем поработаем сегодня?"
        if name
        else "Над чем поработаем сегодня?"
    )
    text = f"{question}\n"
    if day_step:
        text += (
            f"Завтра — предметы по расписанию на {_day_date(1)}; "
            f"Послезавтра — на {_day_date(2)}; "
            "Все предметы — без учёта расписания.\n"
        )
    if note:
        text += f"{note}\n"
    text += "Выберите предмет:"
    markup = InlineKeyboardMarkup(keyboard)
    await _send(update, context, text, reply_markup=markup)
    return MAIN_MENU


async def _ensure_class(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Восстановить класс ученика после рестарта, когда user_data пуст.

    ``class_user`` нужен режимам викторины и контрольной; без него
    ``hp_kontrol`` падает на прямом обращении к ключу, а викторина уходит
    в модель с «None класс».
    """
    if _user_data(context).get("class_user"):
        return
    user_id = _user_id(update)
    if user_id is None:
        return
    try:
        user = await get_user(user_id)
    except Exception:  # noqa: BLE001 — навигация не должна падать из-за БД
        logger.warning("Не удалось прочитать класс ученика", exc_info=True)
        return
    class_num = (user or {}).get("class") if isinstance(user, dict) else None
    if class_num:
        context.user_data["class_user"] = class_num


async def open_topics(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Экран «Над чем поработаем сегодня?» — предметы с учебниками."""
    query = getattr(update, "callback_query", None)
    if query:
        await safe_answer(query)

    user_id = _user_id(update)
    if user_id is None:
        logger.warning("open_topics без пользователя: показывать некому")
        return MAIN_MENU
    await _ensure_class(update, context)
    textbooks = await _user_textbooks(user_id)
    if not textbooks:
        push(update, context, SUBJECTS, day_offset=None)
        if is_admin(user_id):
            text = (
                "Учебник пока не загружен.\n"
                "Загрузите учебник в PDF, чтобы открыть его темы."
            )
            markup = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("Загрузить учебник", callback_data="book_start")],
                    [InlineKeyboardButton("В меню", callback_data="main_menu")],
                ]
            )
        else:
            text = "Учебники ещё не добавлены. Их добавит администратор."
            markup = InlineKeyboardMarkup(
                [[InlineKeyboardButton("В меню", callback_data="main_menu")]]
            )
        await _send(update, context, text, reply_markup=markup)
        return MAIN_MENU

    context.user_data["topic_textbooks"] = textbooks
    schedule = await get_schedule_items(user_id)
    context.user_data["topic_schedule"] = schedule
    return await _render_subjects(update, context, textbooks, schedule, day_offset=1)


async def select_day(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Переключить предметы между завтра, послезавтра и всем расписанием."""
    query = getattr(update, "callback_query", None)
    await safe_answer(query)
    data = getattr(query, "data", None)
    value = data.partition(":")[2] if isinstance(data, str) and data.startswith("tday:") else ""
    if value == "all":
        day_offset = None
    elif value.isascii() and value.isdigit():
        day_offset = int(value)
    else:
        day_offset = 1
    if day_offset not in (None, 1, 2):
        day_offset = 1
    return await _render_subjects(
        update,
        context,
        _user_data(context).get("topic_textbooks"),
        _user_data(context).get("topic_schedule"),
        day_offset=day_offset,
    )


async def select_subject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Загрузить темы выбранного учебника и показать непройденные."""
    query = getattr(update, "callback_query", None)
    await safe_answer(query)
    user_id = _user_id(update)
    if user_id is None:
        logger.warning("select_subject без пользователя: показывать некому")
        return MAIN_MENU
    tail = _callback_tail(update, "tsubj")
    if tail is None:
        return await open_topics(update, context)
    textbook_id = int(tail)
    books = _user_data(context).get("topic_textbooks") or await get_textbooks(
        user_id
    )
    if not isinstance(books, list):
        books = []
    textbook = next(
        (
            book
            for book in books
            if isinstance(book, dict) and book.get("id") == textbook_id
        ),
        None,
    )
    if textbook is None:
        return await open_topics(update, context)

    # Домашка относится к предмету, а не к предыдущему учебнику.
    context.user_data["topic_homework"] = ""
    context.user_data["topic_homework_subject_id"] = None
    return await _show_textbook_topics(update, context, textbook)


async def _show_textbook_topics(
    update: Update, context: ContextTypes.DEFAULT_TYPE, textbook: dict, use_toc: bool = True
):
    """Показать темы учебника; без оглавления — объяснить, что делать."""
    user_id = _user_id(update)
    textbook_id = textbook.get("id")
    if user_id is None or textbook_id is None:
        logger.warning("Нет ученика или учебника: показываю предметы")
        return await open_topics(update, context)
    textbook_id = int(textbook_id)
    # Меню книги — её собственное оглавление; строки открывают обычную карточку.
    from handlers.toc_menu import has_structure, open_flat

    try:
        if await has_structure(textbook_id):
            return await open_flat(update, context, textbook_id)
    except Exception:  # noqa: BLE001 — структура не должна ломать темы
        logger.warning("Структура книги недоступна", exc_info=True)
    context.user_data["toc_available"] = False
    topics = await get_topics_with_progress(user_id, textbook_id)
    if not topics:
        push(update, context, TOPICS, textbook_id=textbook_id, show_done=False)
        keyboard = []
        if textbook.get("owner_user_id", textbook.get("user_id")) == user_id:
            keyboard.append(
                [InlineKeyboardButton("Загрузить оглавление", callback_data=f"book_toc:{textbook_id}")]
            )
        keyboard.extend(
            [
                [InlineKeyboardButton("К предметам", callback_data="nav_back")],
                [InlineKeyboardButton("В меню", callback_data="main_menu")],
            ]
        )
        await _send(
            update,
            context,
            NO_TOC_TEXT.format(title=textbook.get("title", "без названия")),
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return MAIN_MENU

    context.user_data["topic_all"] = topics
    context.user_data["topic_textbook_id"] = textbook_id
    context.user_data["topic_textbook"] = textbook.get("title", "")
    return await _render_topics(update, context, page=0, show_done=False)


async def open_subject_study(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Вход в учёбу по предмету из карточки расписания."""
    query = getattr(update, "callback_query", None)
    if query is not None:
        await safe_answer(query)

    subject_id = _callback_subject_id(
        getattr(query, "data", None), "subj_study"
    )
    user_id = _user_id(update)
    if user_id is None:
        logger.warning("open_subject_study без пользователя: показывать некому")
        return MAIN_MENU
    subject = (
        await get_schedule_item_by_id(user_id, subject_id)
        if subject_id is not None
        else None
    )
    if subject is None:
        await _send(
            update,
            context,
            "Этот предмет больше не найден в расписании.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("В меню", callback_data="main_menu")]]
            ),
        )
        return MAIN_MENU

    subject_name = str(subject.get("subject") or "").strip()
    homework = _homework_preview(subject.get("description"))
    context.user_data["topic_homework"] = homework
    context.user_data["topic_homework_subject_id"] = subject_id if homework else None

    textbook = (
        await get_textbook_by_subject(user_id, subject_name)
        if subject_name
        else None
    )
    if textbook is None and subject_name:
        # Название в расписании и в учебнике может отличаться регистром.
        books = await get_textbooks(user_id)
        context.user_data["topic_textbooks"] = books
        textbook = next(
            (
                book
                for book in books
                if isinstance(book, dict)
                and _subject_key(book.get("subject")) == _subject_key(subject_name)
            ),
            None,
        )
    if textbook is None:
        if is_admin(user_id):
            await _send(
                update,
                context,
                f"{NO_TEXTBOOK_TEXT}\n"
                f"По предмету «{subject_name}» загрузите PDF учебника — "
                "после этого появятся темы.",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "Загрузить учебник", callback_data="book_start"
                            )
                        ],
                        [InlineKeyboardButton("В меню", callback_data="main_menu")],
                    ]
                ),
            )
        else:
            await _send(
                update,
                context,
                f"{NO_TEXTBOOK_TEXT}\n"
                f"По предмету «{subject_name}» учебник пока не добавлен. "
                "Учебники добавляет администрация — напишите, и его добавят.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("В меню", callback_data="main_menu")]]
                ),
            )
        return MAIN_MENU

    # «К предметам» с экрана тем вернёт к выбору предметов, а не в меню.
    push(update, context, SUBJECTS, day_offset=1)
    return await _show_textbook_topics(update, context, textbook)


async def ask_homework(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«Разобрать домашку»: ассистент отвечает по описанию предмета."""
    query = update.callback_query
    if query is not None:
        await safe_answer(query)

    subject_id = _callback_subject_id(getattr(query, "data", None), "hw_ask")
    user_id = _user_id(update)
    if user_id is None:
        logger.warning("ask_homework без пользователя: показывать некому")
        return MAIN_MENU
    subject = (
        await get_schedule_item_by_id(user_id, subject_id)
        if subject_id is not None
        else None
    )
    homework = " ".join(
        str(
            (subject or {}).get("description")
            or _user_data(context).get("topic_homework")
            or ""
        ).split()
    )
    if not homework:
        return await _render_topics(update, context, page=0)

    # Тема ассистента — само домашнее задание: так вопрос сразу про него.
    context.user_data["topic_title"] = homework
    context.user_data["topic_homework"] = _homework_preview(homework)
    context.user_data["topic_homework_subject_id"] = subject_id
    push(
        update,
        context,
        MODE,
        mode="ask",
        subject_id=subject_id,
        title=homework,
    )
    await _send(
        update,
        context,
        f"Домашнее задание: {_homework_preview(homework)}\n\n"
        "Напишите вопрос по домашке — отвечу, опираясь на учебник.",
        reply_markup=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("Назад", callback_data="nav_back")],
                [InlineKeyboardButton("В меню", callback_data="main_menu")],
            ]
        ),
    )
    return GPT


async def _render_topics(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    page: int = 0,
    show_done: bool | None = None,
):
    """Показать страницу непройденных или пройденных тем кнопками."""
    data = _user_data(context)
    if show_done is None:
        show_done = data.get("topic_show_done", False)
    show_done = bool(show_done)
    context.user_data["topic_show_done"] = show_done
    push(
        update,
        context,
        TOPICS,
        textbook_id=data.get("topic_textbook_id"),
        show_done=show_done,
    )
    all_topics = data.get("topic_all")
    if not isinstance(all_topics, list):
        all_topics = []
    topics = [
        topic
        for topic in all_topics
        if isinstance(topic, dict) and bool(topic.get("done")) is show_done
    ]
    context.user_data["topic_list"] = topics
    max_page = max(0, (len(topics) - 1) // PAGE_SIZE)
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 0
    page = min(max(page, 0), max_page)
    start = page * PAGE_SIZE
    chunk = topics[start : start + PAGE_SIZE]

    keyboard = [
        [
            InlineKeyboardButton(
                str(topic.get("title") or "Без названия")[:60],
                callback_data=f"t:{start + i}",
            )
        ]
        for i, topic in enumerate(chunk)
    ]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀ Назад", callback_data=f"tp:{page - 1}"))
    if start + PAGE_SIZE < len(topics):
        nav.append(InlineKeyboardButton("Ещё ▶", callback_data=f"tp:{page + 1}"))
    if nav:
        keyboard.append(nav)
    if show_done:
        keyboard.append(
            [InlineKeyboardButton("К непройденным темам", callback_data="tshow:todo")]
        )
    else:
        keyboard.append(
            [InlineKeyboardButton("Пройденные темы", callback_data="tshow:done")]
        )
    homework = _homework_preview(data.get("topic_homework"))
    homework_subject_id = data.get("topic_homework_subject_id")
    if homework and homework_subject_id is not None:
        keyboard.append(
            [
                InlineKeyboardButton(
                    "Разобрать домашку",
                    callback_data=f"hw_ask:{homework_subject_id}",
                )
            ]
        )
    keyboard.append([InlineKeyboardButton("К предметам", callback_data="nav_back")])
    keyboard.append([InlineKeyboardButton("В меню", callback_data="main_menu")])

    screen_name = "Пройденные темы" if show_done else "Непройденные темы"
    text = (
        f"Над чем поработаем сегодня?\n"
        f"Учебник: {data.get('topic_textbook') or '—'}\n"
        f"{screen_name}: {len(topics)}"
    )
    if homework:
        text += f"\nДомашнее задание: {homework}"
    if not topics:
        if not data.get("topic_textbook"):
            # Экран открыт кнопкой из старого сообщения после перезапуска:
            # список тем ещё не загружен, это не «всё пройдено».
            text += "\nУчебник не выбран — откройте его заново: «К предметам»."
        else:
            text += "\nСписок пуст." if show_done else "\nВсе темы пройдены."
    markup = InlineKeyboardMarkup(keyboard)

    await _send(update, context, text, reply_markup=markup)
    return MAIN_MENU


async def show_done_topics(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Отдельный экран пройденных тем для повторного прохождения."""
    await safe_answer(getattr(update, "callback_query", None))
    return await _render_topics(update, context, page=0, show_done=True)


async def show_pending_topics(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await safe_answer(getattr(update, "callback_query", None))
    return await _render_topics(update, context, page=0, show_done=False)


async def flip_page(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = getattr(update, "callback_query", None)
    await safe_answer(query)
    tail = _callback_tail(update, "tp")
    return await _render_topics(
        update, context, page=int(tail) if tail is not None else 0
    )


async def show_topic_screen(
    update: Update, context: ContextTypes.DEFAULT_TYPE, index: int
):
    """Экран темы: «Уже прошёл», четыре режима и возврат к списку тем."""
    await _ensure_class(update, context)
    topics = _user_data(context).get("topic_list")
    if not isinstance(topics, list) or not topics:
        # Список тем потерян (рестарт, старый callback) — начинаем с предметов.
        logger.info("Список тем пуст — показываю предметы")
        return await open_topics(update, context)
    try:
        index = int(index)
    except (TypeError, ValueError):
        index = 0
    if not 0 <= index < len(topics):
        return await _render_topics(update, context, page=0)

    topic = topics[index]
    if not isinstance(topic, dict):
        return await _render_topics(update, context, page=0)
    title = str(topic.get("title") or "Без названия")
    context.user_data["topic_title"] = title
    context.user_data["topic_id"] = topic.get("id")
    push(
        update,
        context,
        TOPIC,
        topic_index=index,
        topic_id=topic.get("id"),
        title=title,
    )

    keyboard = []
    if topic.get("id") is not None:
        keyboard.append(
            [
                InlineKeyboardButton(
                    "✓ Уже прошёл — скрыть из списка",
                    callback_data=f"tdone:{topic['id']}",
                )
            ]
        )
    keyboard.extend(
        [
            [InlineKeyboardButton("Викторина", callback_data=f"mode:quiz:{index}")],
            [InlineKeyboardButton("Подготовиться к контрольной", callback_data=f"mode:ktrl:{index}")],
            [InlineKeyboardButton("Спросить у Ассистента", callback_data=f"mode:ask:{index}")],
            [InlineKeyboardButton("Пересказать кратко главу", callback_data=f"mode:sum:{index}")],
            [
                InlineKeyboardButton(
                    "Показать главу полностью",
                    callback_data=f"full_chapter:{index}",
                )
            ],
            [
                InlineKeyboardButton(
                    "Показать главу полностью (страницами)",
                    callback_data=f"chapterpdf:{index}",
                )
            ],
            [InlineKeyboardButton("Другая тема", callback_data="nav_back")],
            [InlineKeyboardButton("В меню", callback_data="main_menu")],
        ]
    )
    name = await _student_name(update, context)
    ask = f"{name}, что делаем?" if name else "Что делаем?"
    await _send(
        update,
        context,
        f"Тема: {title}\n\n{ask}",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return MAIN_MENU


async def pick_topic(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Выбрали тему — предлагаем четыре режима."""
    query = getattr(update, "callback_query", None)
    await safe_answer(query)

    tail = _callback_tail(update, "t")
    if tail is None:
        # Битая кнопка: показываем список тем заново, а не падаем.
        logger.info("Некорректный callback темы: %r", getattr(query, "data", None))
        return await open_topics(update, context)
    return await show_topic_screen(update, context, int(tail))


async def mark_topic_done(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Отметить тему пройденной, обновить прогресс и вернуться к списку."""
    query = getattr(update, "callback_query", None)
    await safe_answer(query)
    tail = _callback_tail(update, "tdone")
    if tail is None:
        return await _render_topics(update, context, page=0, show_done=False)
    topic_id = int(tail)
    all_topics = _user_data(context).get("topic_all")
    if not isinstance(all_topics, list) or not any(
        isinstance(topic, dict) and topic.get("id") == topic_id
        for topic in all_topics
    ):
        return await _render_topics(update, context, page=0, show_done=False)

    user_id = _user_id(update)
    if user_id is None:
        return await _render_topics(update, context, page=0, show_done=False)
    await set_topic_status(user_id, topic_id, done=True)
    textbook_id = _user_data(context).get("topic_textbook_id")
    if textbook_id is not None:
        context.user_data["topic_all"] = await get_topics_with_progress(
            user_id, textbook_id
        )
    return await _render_topics(update, context, page=0, show_done=False)


def _split_message(text: str, limit: int = SUMMARY_MESSAGE_LIMIT) -> list[str]:
    """Резать длинный текст по абзацам, не обрывая на полуслове.

    Та же логика, что в ``handlers/gpt_handlers.py``: Telegram не принимает
    сообщения длиннее 4096 символов, поэтому держим запас 3500.
    """
    parts, buffer = [], ""
    for block in text.split("\n\n"):
        if len(buffer) + len(block) + 2 > limit and buffer:
            parts.append(buffer)
            buffer = block
        else:
            buffer = (buffer + "\n\n" + block) if buffer else block
    if buffer:
        parts.append(buffer)
    return parts or [text]


async def send_summary(
    update: Update, context: ContextTypes.DEFAULT_TYPE, topic: dict
) -> int:
    """Пересказать главу коротко и отправить ученику с возвратом.

    Токены берегутся в двух местах: в модель уходит не больше
    ``EXCERPT_CHARS`` символов главы, а готовый пересказ кэшируется парой
    (учебник, тема) — повторный показ не стоит ничего и общий для всех учеников.
    Написанное моделью не обрезаем: длинный пересказ уходит несколькими
    сообщениями по ``SUMMARY_MESSAGE_LIMIT``.
    """
    markup = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Назад", callback_data="nav_back"),
                InlineKeyboardButton("В меню", callback_data="main_menu"),
            ]
        ]
    )
    title = topic.get("title") or _user_data(context).get("topic_title") or ""
    user_id = _user_id(update)
    if user_id is None:
        logger.warning("send_summary без пользователя: показывать некому")
        return MAIN_MENU
    textbook_id = _topic_textbook_id(topic, context)
    book_key = int(textbook_id) if textbook_id else 0

    summary = ""
    if book_key:
        try:
            summary = (await summary_cache.get_summary(book_key, title)) or ""
        except aiosqlite.Error:
            logger.warning("Кэш пересказов недоступен", exc_info=True)
    if not summary:
        # Один бюджет на экран: материал главы и пересказ вместе.
        deadline = llm_deadline(LLM_TIMEOUT_SECONDS)
        chapter = (
            await bounded_context(
                _summary_source(user_id, title, textbook_id),
                label="Пересказ",
                deadline=deadline,
            )
        ).strip()
        if not chapter:
            await _send(update, context, NO_CHAPTER_TEXT, reply_markup=markup)
            return MAIN_MENU

        target = summary_target(len(chapter))
        try:
            summary = (
                await wait_for_llm(
                    llm.ask(
                        system=SUMMARY_SYSTEM.format(limit=target),
                        user=chapter,
                        max_tokens=summary_max_tokens(target),
                    ),
                    deadline,
                )
            ).strip()
        except (asyncio.TimeoutError, llm.LLMError) as exc:
            # В лог — только тип: текст главы и ключ не раскрываем.
            logger.warning("Пересказ: %s", type(exc).__name__)
            await _send(
                update,
                context,
                LLM_ERROR_TEXT,
                reply_markup=llm_error_markup(
                    mode_retry_callback(update, context, "sum")
                ),
            )
            return MAIN_MENU
        if not summary:
            await _send(update, context, SUMMARY_ERROR_TEXT, reply_markup=markup)
            return MAIN_MENU
        if book_key:
            try:
                await summary_cache.put_summary(book_key, title, summary)
            except aiosqlite.Error:
                logger.warning("Не удалось сохранить пересказ в кэш", exc_info=True)

    parts = _split_message(summary)
    await _send(update, context, parts[0], reply_markup=markup)
    for extra in parts[1:]:
        await _send_fresh(update, context, extra, reply_markup=markup)
    return MAIN_MENU


async def _summary_source(user_id: int, title: str, textbook_id) -> str:
    """Материал главы для пересказа: MD без конспекта, кэш — только резерв."""
    excerpt = await get_chapter_excerpt(user_id, title, textbook_id)
    if excerpt:
        return excerpt
    if not textbook_id:
        return await get_topic_context(user_id, title)
    return await get_topic_context(user_id, title, textbook_id=textbook_id)


_SENTENCE_END = re.compile(r"[.!?…]+[\"'»)\]]?(?=\s)")


def _cut_position(text: str, start: int, end: int, limit: int) -> int:
    """Где резать кусок [start, end), чтобы не оборвать слово или абзац."""
    window = text[start:end]
    floor = max(1, int(limit * 0.6))
    for sep in ("\n\n", "\n"):
        pos = window.rfind(sep)
        if pos >= floor:
            return start + pos + len(sep)
    ends = [
        match.end()
        for match in _SENTENCE_END.finditer(window)
        if match.start() >= floor
    ]
    if ends:
        return start + ends[-1]
    pos = window.rfind(" ")
    if pos > 0:
        return start + pos + 1
    # Совсем без пробелов: режем по лимиту, иначе часть не влезет.
    return end


def _split_full_chapter(
    text: str, limit: int = FULL_CHAPTER_PART_CHARS
) -> list[str]:
    """Разбить главу на части не длиннее limit, не обрывая слова.

    Части — подряд идущие куски исходного текста, поэтому
    ``"".join(parts) == text``: ученик видит главу без потерь и вставок.
    """
    if not text:
        return []
    parts: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + limit, len(text))
        if end < len(text):
            end = _cut_position(text, start, end, limit)
        parts.append(text[start:end])
        start = end
    return parts


def _fit_full_chapter(text: str, limit: int = FULL_CHAPTER_LIMIT) -> str:
    """Обрезать главу до limit символов по границе слова."""
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: _cut_position(text, 0, limit, limit)].strip()


def _chapter_part_text(part: str, number: int, total: int, title: str = "") -> str:
    """Подпись части главы: название темы, номер и границы главы.

    Без названия и явных «начало/конец» девять сообщений подряд сливаются:
    ученик не понимает, где глава началась и где закончилась.
    """
    name = f"«{title}»" if title else "Глава"
    if total <= 1:
        return f"{name} — глава целиком\n\n{part}"
    if number == 1:
        header = f"{name}\nЧасть 1 из {total} — начало главы"
    else:
        header = f"{name} · часть {number} из {total}"
    if number == total:
        return f"{header}\n\n{part}\n\n— Конец главы —"
    return f"{header}\n\n{part}"


def _chapter_markup() -> InlineKeyboardMarkup:
    """Кнопки под последней частью главы."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Назад", callback_data="nav_back"),
                InlineKeyboardButton("В меню", callback_data="main_menu"),
            ]
        ]
    )


# Картинки из MD учебника: ![рис. N.i](img/page_N_i.jpeg).
_MD_IMAGE_LINK = re.compile(r"!\[([^\]]*)\]\(([^)]*)\)")
# Невидимые маркеры на месте ссылок: по ним видно, какая картинка к какой части.
_IMAGE_MARK = "\u2063"
_IMAGE_MARK_RE = re.compile("\u2063(\\d+)\u2063")
_FIGURE_MENTION_RE = re.compile(r"(?i)рис(?:ун\w*|\.)?\s*(\d+)")
_MD_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_MD_BULLET = re.compile(r"^(\s*)[-•]\s+(.*)$")
_CODE_SPAN = re.compile(r"`([^`\n]+)`")
_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_ITALIC = re.compile(r"(?<!\*)\*(?!\s)([^*\n]+?)(?<!\s)\*(?!\*)")
_TABLE_SEPARATOR_CELL = re.compile(r"^:?-{2,}:?$")


def _strip_markdown_images(text: str) -> str:
    """Вырезать ссылки на картинки: в сообщении им делать нечего."""
    return _MD_IMAGE_LINK.sub("", text)


def _image_caption(alt: str, number: int) -> str:
    """Подпись «Рис. N.i» из alt-текста ссылки."""
    caption = " ".join(str(alt or "").split())
    if not caption:
        return f"Рис. {number}"
    return (caption[:1].upper() + caption[1:])[:MAX_PHOTO_CAPTION]


def _chapter_image_refs(text: str) -> list[tuple[str, str]]:
    """Пары (подпись, относительный путь) из ссылок главы, в порядке текста."""
    refs: list[tuple[str, str]] = []
    for match in _MD_IMAGE_LINK.finditer(text):
        target = match.group(2).strip()
        # Отбросить необязательный title: ![alt](img/x.png "заголовок").
        target = target.split()[0] if target else ""
        target = target.strip("<>")
        if not target or "://" in target or target.startswith("data:"):
            continue
        refs.append((_image_caption(match.group(1), len(refs) + 1), target))
    return refs


def _mark_chapter_images(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Заменить ссылки на картинки невидимыми маркерами, сохранив позиции.

    Главу режут на части, и картинка должна уйти рядом с той частью, где на неё
    ссылаются, а не одной кучей в конце.
    """
    refs: list[tuple[str, str]] = []
    pieces: list[str] = []
    last = 0
    for match in _MD_IMAGE_LINK.finditer(text):
        target = match.group(2).strip()
        target = target.split()[0] if target else ""
        target = target.strip("<>")
        accepted = bool(target) and "://" not in target and not target.startswith("data:")
        pieces.append(text[last : match.start()])
        if accepted:
            refs.append((_image_caption(match.group(1), len(refs) + 1), target))
            pieces.append(f"{_IMAGE_MARK}{len(refs) - 1}{_IMAGE_MARK}")
        last = match.end()
    pieces.append(text[last:])
    return "".join(pieces), refs


def _part_images(part: str) -> tuple[str, list[int], list[int]]:
    """Текст части без маркеров, номера ссылок и номера упомянутых «Рис. N»."""
    indexes = [int(match.group(1)) for match in _IMAGE_MARK_RE.finditer(part)]
    clean = _IMAGE_MARK_RE.sub("", part)
    mentions = [int(number) for number in _FIGURE_MENTION_RE.findall(clean)]
    return clean, indexes, mentions


def _images_for_part(
    images: list[tuple[Path, str] | None],
    indexes: list[int],
    mentions: list[int],
    sent: set[str],
) -> list[tuple[Path, str]]:
    """Картинки конкретной части: по ссылкам и по упоминаниям «Рис. N»."""
    chosen: list[tuple[Path, str]] = []
    for index in indexes:
        if 0 <= index < len(images):
            entry = images[index]
            if entry is None:
                continue
            path, caption = entry
            if str(path) not in sent:
                chosen.append((path, caption))
                sent.add(str(path))
    if chosen:
        return chosen
    # Ссылки потерялись (скан), но в тексте написано «на рисунке 7» — ищем подпись.
    for number in mentions:
        for entry in images:
            if entry is None:
                continue
            path, caption = entry
            if str(path) in sent:
                continue
            if re.search(rf"(?i)рис\w*\.?\s*{number}(?:\D|$)", caption):
                chosen.append((path, caption))
                sent.add(str(path))
                break
    return chosen


#: Меньше этого по любой стороне — обрывок буквы из PDF, а не рисунок.
MIN_IMAGE_SIDE = 64


def _looks_like_figure(path: Path) -> bool:
    """Отсеять обрывки букв: конвертер сохраняет их как отдельные картинки.

    Размеры читаются Pillow; если файл не открылся (например, тестовая
    заглушка вместо JPEG), картинку не отбрасываем — пусть решает Telegram.
    """
    try:
        with Image.open(path) as image:
            width, height = image.size
    except Exception:  # noqa: BLE001 — не изображение: не нам судить
        return True
    return min(width, height) >= MIN_IMAGE_SIDE


def _resolve_images_mapped(
    image_dir: Path | None, refs: list[tuple[str, str]]
) -> list[tuple[Path, str] | None]:
    """Картинки в порядке ссылок; None на месте отсутствующей или битой.

    Порядок важен: по нему часть главы находит свои рисунки. Если просто
    выбросить плохие ссылки, индексы сместятся и «Рис. 12» покажет чужой файл.
    """
    if image_dir is None:
        return [None for _ in refs]
    root = Path(image_dir)
    try:
        root_resolved = root.resolve()
    except OSError:
        return [None for _ in refs]
    resolved: list[tuple[Path, str] | None] = []
    for caption, relative in refs:
        try:
            path = (root / relative).resolve()
            path.relative_to(root_resolved)
            if not path.is_file():
                raise OSError("нет файла")
            if path.stat().st_size > MAX_IMAGE_BYTES:
                raise OSError("файл большой")
        except (OSError, ValueError):
            resolved.append(None)
            continue
        resolved.append((path, caption) if _looks_like_figure(path) else None)
    return resolved


def _resolve_chapter_images(
    image_dir: Path | None, refs: list[tuple[str, str]]
) -> list[tuple[Path, str]]:
    """Абсолютные пути существующих картинок не больше 5 МБ.

    Битые ссылки и слишком крупные файлы пропускаются: остальные картинки
    главы всё равно должны уйти.
    """
    if image_dir is None:
        return []
    root = Path(image_dir)
    try:
        root_resolved = root.resolve()
    except OSError:
        return []
    images: list[tuple[Path, str]] = []
    for caption, relative in refs:
        try:
            path = (root / relative).resolve()
            path.relative_to(root_resolved)
        except (OSError, ValueError):
            logger.info("Глава: картинка вне папки учебника — %s", relative)
            continue
        try:
            if not path.is_file():
                logger.info("Глава: картинки нет на диске — %s", relative)
                continue
            if path.stat().st_size > MAX_IMAGE_BYTES:
                logger.info("Глава: картинка больше 5 МБ — %s", relative)
                continue
        except OSError:
            logger.info("Глава: картинку не прочитать — %s", relative)
            continue
        if not _looks_like_figure(path):
            logger.info("Глава: обрывок вместо рисунка — %s", relative)
            continue
        images.append((path, caption))
    return images


async def _book_md_dir(user_id: int) -> Path | None:
    """Папка MD последнего учебника: там же лежат img/ и сам .md."""
    try:
        books = await get_textbooks(user_id)
    except Exception:  # noqa: BLE001 — картинки не должны ронять главу
        logger.warning("Глава: не удалось найти папку учебника", exc_info=True)
        return None
    if not isinstance(books, list) or not books:
        return None
    latest = books[-1] if isinstance(books[-1], dict) else {}
    local_path = str(latest.get("local_path") or "").strip()
    if not local_path:
        return None
    try:
        return Path(local_path).expanduser().parent
    except (OSError, ValueError):
        return None


async def _send_chapter_images(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    images: list[tuple[Path, str]],
) -> None:
    """Отправить картинки главы фотографиями; битая картинка не мешает другим."""
    if not images:
        return
    chat_id = _chat_id(update)
    bot = getattr(context, "bot", None)
    if chat_id is None or bot is None:
        logger.warning("Глава: некуда отправить картинки")
        return
    photo_ids = list(context.user_data.get("chapter_photo_ids", []))
    for path, caption in images[:MAX_IMAGES]:
        try:
            message = await bot.send_photo(
                chat_id=chat_id, photo=str(path), caption=caption
            )
            message_id = getattr(message, "message_id", None)
            if message_id is not None:
                photo_ids.append((chat_id, message_id))
        except Exception:  # noqa: BLE001 — частичный успех лучше падения
            logger.warning("Глава: картинка %s не отправлена", path.name, exc_info=True)
    context.user_data["chapter_photo_ids"] = photo_ids


def _escape_html(text: str) -> str:
    """Экранировать &, <, > до вставки тегов."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _inline_html(escaped: str) -> str:
    """``**жирный**``, ``*курсив*``, ```код``` → теги Telegram HTML."""
    codes: list[str] = []

    def keep_code(match: re.Match) -> str:
        codes.append(match.group(1))
        return f"\x00{len(codes) - 1}\x00"

    line = _CODE_SPAN.sub(keep_code, escaped)
    line = _BOLD.sub(r"<b>\1</b>", line)
    line = _ITALIC.sub(r"<i>\1</i>", line)
    for index, code in enumerate(codes):
        line = line.replace(f"\x00{index}\x00", f"<code>{code}</code>")
    return line


def _is_table_line(line: str) -> bool:
    stripped = line.strip()
    return stripped.startswith("|") and stripped.count("|") >= 2


def _table_cells(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_table_separator(cells: list[str]) -> bool:
    filled = [cell for cell in cells if cell]
    return bool(filled) and all(
        _TABLE_SEPARATOR_CELL.match(cell) for cell in filled
    )


def _render_table(rows: list[str]) -> str:
    """Таблица → <pre> с колонками, выровненными пробелами.

    Шапка остаётся первой строкой, markdown-разделитель |---| выбрасывается,
    сами вертикальные черты в текст не попадают.
    """
    parsed = [_table_cells(row) for row in rows]
    parsed = [cells for cells in parsed if not _is_table_separator(cells)]
    if not parsed:
        return ""
    columns = max(len(cells) for cells in parsed)
    widths = [
        max(len(cells[index]) if index < len(cells) else 0 for cells in parsed)
        for index in range(columns)
    ]
    lines = []
    for cells in parsed:
        padded = [
            (cells[index] if index < len(cells) else "").ljust(widths[index])
            for index in range(columns)
        ]
        lines.append("  ".join(padded).rstrip())
    return "<pre>" + _escape_html("\n".join(lines)) + "</pre>"


def _md_line_to_html(line: str) -> str:
    """Одна строка markdown → строка Telegram HTML."""
    heading = _MD_HEADING.match(line)
    if heading:
        title = _inline_html(_escape_html(heading.group(1)))
        # Заголовок уже жирный: вложенный <b> не нужен.
        title = title.replace("<b>", "").replace("</b>", "")
        return f"<b>{title}</b>"
    bullet = _MD_BULLET.match(line)
    if bullet:
        return f"{bullet.group(1)}• {_inline_html(_escape_html(bullet.group(2)))}"
    return _inline_html(_escape_html(line))


#: Нумерованный пункт списка: «1. Текст».
_MD_ORDERED = re.compile(r"^\s*\d{1,3}[.)]\s+\S")
#: Строка короче этого и с точкой в конце — конец абзаца в PDF-вёрстке.
_PARAGRAPH_EDGE_CHARS = 62


def _is_list_line(line: str) -> bool:
    return bool(_MD_BULLET.match(line) or _MD_ORDERED.match(line))


def _ends_paragraph(line: str, following: str) -> bool:
    """Похожа ли строка на последнюю строку абзаца.

    PDF-вёрстка переносит строки по ширине колонки, абзацного отступа в MD нет.
    Конец абзаца узнаём по короткой строке с точкой и заглавной букве в начале
    следующей: иначе весь текст страницы склеивается в один абзац.
    """
    stripped = line.strip()
    following = following.strip()
    if not stripped or not following or len(stripped) > _PARAGRAPH_EDGE_CHARS:
        return False
    if not re.search(r"[.!?…]\s*$", stripped):
        return False
    if not following[0].isupper():
        return False
    return not (_MD_HEADING.match(following) or _is_list_line(following))


def _merge_lines(lines: list[str]) -> str:
    """Склеить переносы PDF в одну строку, убирая дефис на переносе слова."""
    merged = ""
    for line in lines:
        piece = line.replace("\xa0", " ").strip()
        if not piece:
            continue
        if not merged:
            merged = piece
        elif merged.endswith("-") and not merged.endswith("--"):
            merged = merged[:-1] + piece  # «веще-» + «ства» → «вещества»
        else:
            merged = f"{merged} {piece}"
    return merged


def _paragraph_html(lines: list[str]) -> str:
    """Абзац из строк PDF → одна строка Telegram HTML."""
    return _inline_html(_escape_html(_merge_lines(lines)))


def _join_chunks(chunks: list[tuple[bool, str]]) -> str:
    """Склеить куски блока: пункты списка построчно, всё остальное — абзацами."""
    result = ""
    previous_list = False
    for is_list, chunk in chunks:
        if not result:
            result = chunk
        elif is_list and previous_list:
            result = f"{result}\n{chunk}"
        else:
            result = f"{result}\n\n{chunk}"
        previous_list = is_list
    return result


def _render_block(lines: list[str]) -> str:
    """Один блок markdown (между пустыми строками) → HTML с абзацами."""
    chunks: list[tuple[bool, str]] = []
    paragraph: list[str] = []
    table: list[str] = []
    special: tuple[bool, list[str]] | None = None

    def flush_paragraph() -> None:
        if paragraph:
            chunks.append((False, _paragraph_html(paragraph)))
            paragraph.clear()

    def flush_special() -> None:
        nonlocal special
        if special is not None:
            is_list, items = special
            chunks.append((is_list, _md_line_to_html(_merge_lines(items))))
            special = None

    def flush_table() -> None:
        if table:
            rendered = _render_table(table)
            if rendered:
                chunks.append((False, rendered))
            table.clear()

    for index, line in enumerate(lines):
        if _is_table_line(line):
            flush_paragraph()
            flush_special()
            table.append(line)
            continue
        flush_table()
        is_list = _is_list_line(line)
        if _MD_HEADING.match(line) or is_list:
            flush_paragraph()
            flush_special()
            special = (is_list, [line])
            continue
        if special is not None and line[:1].islower():
            # Заголовок или пункт списка, оборванный переносом PDF.
            special[1].append(line)
            continue
        flush_special()
        paragraph.append(line)
        following = lines[index + 1] if index + 1 < len(lines) else ""
        if _ends_paragraph(line, following):
            flush_paragraph()
    flush_table()
    flush_paragraph()
    flush_special()
    return _join_chunks(chunks)


def _md_to_html(text: str) -> str:
    """Markdown главы → Telegram HTML: абзацы, заголовки, списки, таблицы.

    Абзацы разделяются пустой строкой: Telegram показывает её как разрыв, а не
    клеит соседние строки в одну простыню.
    """
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in text.split("\n"):
        if not line.strip():
            if current:
                blocks.append(current)
                current = []
            continue
        current.append(line)
    if current:
        blocks.append(current)
    rendered = [_render_block(block) for block in blocks]
    return "\n\n".join(part for part in rendered if part)


async def _send_chapter_fresh(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    html: str,
    plain: str,
    reply_markup=None,
):
    """Новое сообщение с HTML; при отказе Telegram — повтор без разметки."""
    chat_id = _chat_id(update)
    bot = getattr(context, "bot", None)
    if chat_id is None or bot is None:
        logger.warning("Экран не показан: в update нет ни чата, ни пользователя")
        return None
    try:
        return await bot.send_message(
            chat_id, html, parse_mode="HTML", reply_markup=reply_markup
        )
    except BadRequest as error:
        logger.warning(
            "Глава: HTML не принят (%s) — повторяю без разметки", error
        )
    except Exception:  # noqa: BLE001 — сеть: повтор мог бы задвоить сообщение
        logger.warning("Не удалось отправить часть главы", exc_info=True)
        return None
    try:
        return await bot.send_message(chat_id, plain, reply_markup=reply_markup)
    except Exception:  # noqa: BLE001
        logger.warning("Не удалось отправить часть главы", exc_info=True)
        return None


async def _send_chapter_part(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    html: str,
    plain: str,
    reply_markup=None,
    edit: bool = True,
):
    """Часть главы с HTML-разметкой; BadRequest → та же часть простым текстом."""
    query = getattr(update, "callback_query", None)
    if edit and _editable(query):
        try:
            await query.edit_message_text(
                html, parse_mode="HTML", reply_markup=reply_markup
            )
            return None
        except BadRequest as error:
            if "not modified" in str(error).lower():
                return None
            logger.warning(
                "Глава: HTML-правка отклонена (%s) — повторяю без разметки", error
            )
        except (TypeError, AttributeError):
            # Сообщение под кнопкой недоступно — уйдёт новым.
            pass
        except Exception:  # noqa: BLE001 — сеть: повтор мог бы задвоить часть
            logger.warning("Глава: HTML-правка не доставлена", exc_info=True)
            return None
        try:
            await query.edit_message_text(plain, reply_markup=reply_markup)
            return None
        except Exception:  # noqa: BLE001
            logger.warning("Глава: правка без разметки не удалась", exc_info=True)
    return await _send_chapter_fresh(update, context, html, plain, reply_markup)


async def _read_full_chapter_text(
    user_id: int, title: str, textbook_id: int | None = None
) -> tuple[str, Path | None, bool]:
    """(текст, папка рисунков, признак «из MD») для полной главы.

    Сначала MD учебника: только там сохранены переносы строк, абзацы и ссылки
    на рисунки. Кэш — запасной путь: он хранит склеенный текст без картинок.
    """
    source = await get_full_chapter(user_id, title, textbook_id)
    if source.text:
        return source.text, source.image_dir, True
    logger.info(
        "Полная глава: MD для «%s» не найден — показываю кэш без картинок", title
    )
    cached = await get_topic_context(
        user_id, title, max_chars=_FULL_CHAPTER_READ_LIMIT, textbook_id=textbook_id
    )
    return str(cached or ""), None, False


async def _delete_old_chapter_parts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Убрать части предыдущей главы, чтобы две копии не путались.

    Повторное нажатие «Показать главу полностью» иначе оставляет в чате
    прошлую копию, и ученик видит два «Часть 1 из 9».
    """
    message_ids = _user_data(context).pop("chapter_part_ids", None)
    stored_chat = _user_data(context).pop("chapter_parts_chat_id", None)
    chat_id = stored_chat or _chat_id(update)
    bot = getattr(context, "bot", None)
    if not message_ids or chat_id is None or bot is None:
        return
    for message_id in message_ids:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
        except Exception:  # noqa: BLE001 — старше 48 часов или уже удалено
            pass


async def send_full_chapter(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    title: str | None = None,
    textbook_id=_MISSING,
) -> int:
    """Показать главу целиком частями: только текст учебника, без модели."""
    await clear_screen_photos(context)
    # Повторное нажатие не должно оставлять вчерашнюю копию главы в чате.
    await _delete_old_chapter_parts(update, context)
    markup = _chapter_markup()
    title = str(title or _user_data(context).get("topic_title") or "").strip()
    user_id = _user_id(update)
    if user_id is None:
        logger.warning("send_full_chapter без пользователя: показывать некому")
        return MAIN_MENU
    if textbook_id is _MISSING:
        textbook_id = _user_data(context).get("topic_textbook_id")
    try:
        text, image_dir, from_md = await asyncio.wait_for(
            _read_full_chapter_text(user_id, title, textbook_id),
            timeout=FULL_CHAPTER_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        # Чтение главы — единственный долгий шаг: без модели, но с бюджетом.
        logger.warning(
            "Полная глава: чтение дольше %s с", FULL_CHAPTER_TIMEOUT_SECONDS
        )
        await _send(update, context, FULL_CHAPTER_ERROR_TEXT, reply_markup=markup)
        return MAIN_MENU
    except OSError as error:
        logger.warning("Полная глава: чтение не удалось — %s", type(error).__name__)
        await _send(update, context, FULL_CHAPTER_ERROR_TEXT, reply_markup=markup)
        return MAIN_MENU

    raw = str(text or "")
    marked, image_refs = _mark_chapter_images(raw)
    chapter = _fit_full_chapter(marked)
    if not chapter:
        await _send(update, context, NO_CHAPTER_TEXT, reply_markup=markup)
        return MAIN_MENU

    images: list[tuple[Path, str] | None] = []
    if image_refs:
        directory = image_dir
        if directory is None and not from_md:
            directory = await _book_md_dir(user_id)
        images = _resolve_images_mapped(directory, image_refs)
    sent_images: set[str] = set()
    photos_sent = 0

    parts = _split_full_chapter(chapter)
    total = len(parts)
    sent_ids: list[int] = []
    query = getattr(update, "callback_query", None)
    for number, part in enumerate(parts, start=1):
        clean_part, image_indexes, mentions = _part_images(part)
        plain = _chapter_part_text(clean_part, number, total, title)
        message = await _send_chapter_part(
            update,
            context,
            _md_to_html(plain),
            plain,
            reply_markup=markup if number == total else None,
            edit=number == 1,
        )
        if message is not None:
            sent_ids.append(getattr(message, "id", None) or getattr(message, "message_id", 0))
        elif number == 1:
            edited = getattr(query, "message", None) if query is not None else None
            if edited is not None:
                sent_ids.append(getattr(edited, "message_id", 0))
        # Рисунки этой части идут сразу под её текстом, а не пачкой в конце.
        if images and photos_sent < MAX_IMAGES:
            chosen = _images_for_part(images, image_indexes, mentions, sent_images)
            if chosen:
                chosen = chosen[: MAX_IMAGES - photos_sent]
                photos_sent += len(chosen)
                await _send_chapter_images(update, context, chosen)
    context.user_data["chapter_part_ids"] = [int(i) for i in sent_ids if i]
    context.user_data["chapter_parts_chat_id"] = _chat_id(update)
    if photos_sent:
        # Кнопки висели над последним рисунком — повторяем их под картинками.
        await context.bot.send_message(
            chat_id=_chat_id(update), text="— конец главы —", reply_markup=markup
        )
    return MAIN_MENU


async def show_full_chapter(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Кнопка «Показать главу полностью»: глава из учебника без модели."""
    query = getattr(update, "callback_query", None)
    await safe_answer(query)
    tail = _callback_tail(update, "full_chapter")
    if tail is None:
        logger.info("Некорректный callback главы: %r", getattr(query, "data", None))
        return await _render_topics(update, context, page=0)
    topics = _user_data(context).get("topic_list")
    topics = topics if isinstance(topics, list) else []
    index = int(tail)
    topic = topics[index] if 0 <= index < len(topics) else None
    if not isinstance(topic, dict):
        return await _render_topics(update, context, page=0)
    title = str(topic.get("title") or "Без названия")
    context.user_data["topic_title"] = title
    context.user_data["topic_id"] = topic.get("id")
    push(update, context, TOPIC, topic_index=index, topic_id=topic.get("id"), title=title)
    push(update, context, MODE, mode="full_chapter")
    return await send_full_chapter(
        update, context, title, textbook_id=_topic_textbook_id(topic, context)
    )


async def show_chapter_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«Показать главу полностью (PDF)» для книг без дерева: страницы PDF."""
    query = getattr(update, "callback_query", None)
    await safe_answer(query)
    tail = _callback_tail(update, "chapterpdf")
    if tail is None:
        return await _render_topics(update, context, page=0)
    topics = _user_data(context).get("topic_list")
    topics = topics if isinstance(topics, list) else []
    index = int(tail)
    topic = topics[index] if 0 <= index < len(topics) else None
    if not isinstance(topic, dict):
        return await _render_topics(update, context, page=0)
    title = str(topic.get("title") or "Без названия")
    textbook_id = _topic_textbook_id(topic, context)
    number_match = re.search(r"§\s*(\d+)", title)
    if textbook_id is None:
        await context.bot.send_message(
            chat_id=_chat_id(update),
            text="Для этой темы не нашёл страницы книги в PDF.",
        )
        return MAIN_MENU
    if number_match is None:
        from services import book_pages as _bp

        bounds = await asyncio.to_thread(_bp.pages_by_title, textbook_id, title)
        if bounds is None:
            await context.bot.send_message(
                chat_id=_chat_id(update),
                text="Для этой темы не нашёл страницы книги в PDF.",
            )
            return MAIN_MENU
        images = []
        for page_number in range(bounds[0], bounds[1] + 1):
            path = await asyncio.to_thread(_bp.page_file, textbook_id, page_number)
            if path is not None:
                images.append(path)
        paths = images
    else:
        from services import book_pages as _bp

        paths = await asyncio.to_thread(
            _bp.section_images, textbook_id, number_match.group(1), title
        )
    from telegram import InputMediaPhoto

    if not paths:
        await context.bot.send_message(
            chat_id=_chat_id(update),
            text="Не удалось подготовить страницы книги для этой темы.",
        )
        return MAIN_MENU
    old = _user_data(context).pop("chapter_pdf_message", None)
    if old:
        try:
            await context.bot.delete_message(chat_id=_chat_id(update), message_id=int(old))
        except Exception:
            pass
    sent: list[int] = []
    for start in range(0, len(paths), 10):
        chunk = paths[start : start + 10]
        streams = [open(path, "rb") for path in chunk]
        try:
            media = [InputMediaPhoto(stream) for stream in streams]
            messages = await context.bot.send_media_group(
                chat_id=_chat_id(update), media=media
            )
            sent.extend(message.message_id for message in messages)
        finally:
            for stream in streams:
                stream.close()
    if query is not None and query.message is not None:
        try:
            await context.bot.delete_message(
                chat_id=_chat_id(update), message_id=query.message.message_id
            )
        except Exception:
            pass
    keyboard = _topic_keyboard(topic, index)
    card = await _send(
        update,
        context,
        "Тема: " + title + "\n\nЧто делаем?",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    _user_data(context)["chapter_pdf_message"] = (
        card.message_id if card is not None else None
    )
    return MAIN_MENU


async def run_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Запуск выбранного режима по выбранной теме."""
    query = getattr(update, "callback_query", None)
    await safe_answer(query)
    await _ensure_class(update, context)

    parts = str(getattr(query, "data", "") or "").split(":")
    if len(parts) != 3 or parts[0] != "mode" or not parts[2].isdigit():
        logger.info("Некорректный callback режима: %r", getattr(query, "data", None))
        return await _render_topics(update, context, page=0)
    _, mode, index = parts
    topics = _user_data(context).get("topic_list")
    try:
        topic = topics[int(index)] if isinstance(topics, list) else None
    except (ValueError, IndexError):
        topic = None
    if not isinstance(topic, dict):
        return await _render_topics(update, context, page=0)

    title = str(topic.get("title") or "Без названия")
    context.user_data["topic_title"] = title
    push(
        update,
        context,
        MODE,
        mode=mode,
        topic_index=int(index),
        topic_id=topic.get("id"),
        title=title,
    )

    if mode == "quiz":
        # victor_asver ждёт сообщение; из меню его нет — подкладываем тему.
        return await victor_asver(update, context)
    if mode == "ktrl":
        return await hp_kontrol(update, context)
    if mode == "sum":
        return await send_summary(update, context, topic)

    # ассистент: спрашиваем вопрос уже внутри темы
    await _send(
        update,
        context,
        f"Тема: {title}\n\nНапишите вопрос по этой теме — "
        "отвечу, опираясь на учебник.",
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "Тема пройдена", callback_data=f"tdone:{topic['id']}"
                    )
                ],
                [InlineKeyboardButton("Назад", callback_data="nav_back")],
                [InlineKeyboardButton("В меню", callback_data="main_menu")],
            ]
        ),
    )
    return GPT


async def pick_mode_stub(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Ответ на «Над чем поработаем сегодня?» из главного меню."""
    return await open_topics(update, context)
