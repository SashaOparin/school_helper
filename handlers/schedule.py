import asyncio
import base64
import html
import io
import logging
import re
from PIL import Image, ImageOps
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import ContextTypes
from config.states import TEMPLES
from services.gpt_schedule import get_schedule_from_gpt
from handlers.main_menu_handlers import main_menu
from handlers.ui import safe_answer, safe_edit
from db.schedule_crud import (
    add_schedule_items,
    archive_schedule_item,
    delete_schedule_items,
    get_schedule_item_by_id,
    get_schedule_items,
    restore_schedule_item,
    update_subject_description,
    update_subject_time,
)
from config.states import EDITING_DESC, MANUAL_DAY, MANUAL_TEXT, MANUAL_PREVIEW


logger = logging.getLogger(__name__)


TIME_RANGE_PATTERN = re.compile(
    r"\s*((?:[01]?[0-9]|2[0-3])):([0-5][0-9])\s*[-–—]\s*"
    r"((?:[01]?[0-9]|2[0-3])):([0-5][0-9])\s*"
)


NO_LESSONS_TEXT = (
    "Вы ещё не добавили ни одного урока. Пришлите фото или добавьте вручную."
)


async def schedule_added(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Завершить загрузку, но не рапортовать об успехе при пустой базе."""
    query = update.callback_query
    lessons = await get_schedule_items(update.effective_user.id)
    if not lessons:
        if query is not None:
            await safe_answer(query)
            return await _show_schedule_upload(query, text=NO_LESSONS_TEXT)
        await update.effective_message.reply_text(NO_LESSONS_TEXT)
        return TEMPLES

    if query:
        await safe_answer(query, "Расписание сохранено")
    return await open_schedule(update, context, answer=False)


async def start_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)
    return await _show_schedule_upload(query)


def _upload_markup() -> InlineKeyboardMarkup:
    """Клавиатура экрана загрузки расписания."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Добавить урок вручную", callback_data="manual_add"
                )
            ],
            [InlineKeyboardButton("Завершить", callback_data="schedule_added")],
            [InlineKeyboardButton("В главное меню", callback_data="main_menu")],
        ]
    )


async def _show_schedule_upload(
    query, text="Вы зашли в расписание дз. Отправляйте расписание по одному фото за раз."
):
    markup = _upload_markup()
    await safe_edit(
        query,
        text=text,
        reply_markup=markup,
    )
    return TEMPLES


# -------------------- Ручное добавление урока --------------------

MANUAL_DAYS = (
    ("пн", "понедельник"),
    ("вт", "вторник"),
    ("ср", "среда"),
    ("чт", "четверг"),
    ("пт", "пятница"),
    ("сб", "суббота"),
    ("вс", "воскресенье"),
)
MANUAL_SUBJECT_MAX_LENGTH = 50
MANUAL_ROOM_MAX_LENGTH = 20
MANUAL_MAX_NUMBER = 12
MANUAL_NUMBER_PATTERN = re.compile(r"^[0-9]+$")
MANUAL_ROOM_PREFIX_PATTERN = re.compile(
    r"(?:^|\s)(?:каб(?:инет)?\.?)\s*(\S+)\s*$", re.IGNORECASE
)
MANUAL_ROOM_TOKEN_PATTERN = re.compile(r"^[0-9]{1,3}[A-Za-zА-Яа-яЁё]?$")
MANUAL_PROMPT = (
    "Напиши урок в формате: номер время предмет кабинет. "
    "Пример: 2 08:05-08:45 История 12"
)
MANUAL_CANCEL_MARKUP = InlineKeyboardMarkup(
    [[InlineKeyboardButton("Отмена", callback_data="manual_cancel")]]
)
MANUAL_PREVIEW_MARKUP = InlineKeyboardMarkup(
    [
        [InlineKeyboardButton("Сохранить", callback_data="manual_save")],
        [InlineKeyboardButton("Отмена", callback_data="manual_cancel")],
    ]
)


def _looks_like_manual_time(token: str) -> bool:
    """Похоже ли слово на время, чтобы объяснить ошибку именно времени."""
    if ":" in token:
        return True
    if "–" in token or "—" in token:
        return True
    return "-" in token and any(char.isdigit() for char in token)


def _manual_time_range(token: str):
    """Вернуть (начало, конец) или причину, почему время не подходит."""
    match = TIME_RANGE_PATTERN.fullmatch(token)
    if match is None:
        return None, (
            "Время должно быть в формате ЧЧ:ММ-ЧЧ:ММ, например 08:05-08:45."
        )

    start_hour, start_minute, end_hour, end_minute = map(int, match.groups())
    if start_hour * 60 + start_minute >= end_hour * 60 + end_minute:
        return None, "Конец урока должен быть позже его начала."

    return (
        f"{start_hour:02d}:{start_minute:02d}",
        f"{end_hour:02d}:{end_minute:02d}",
    ), None


def _split_manual_room(tail: str) -> tuple[str, str]:
    """Отделить кабинет от предмета: «История каб. 12» и «История 12»."""
    match = MANUAL_ROOM_PREFIX_PATTERN.search(tail)
    if match is not None:
        return tail[: match.start()].strip(), match.group(1)

    parts = tail.rsplit(" ", 1)
    if len(parts) == 2 and MANUAL_ROOM_TOKEN_PATTERN.fullmatch(parts[1]):
        return parts[0].strip(), parts[1]
    # Одинокое «12» после времени — это кабинет, а не название предмета.
    if MANUAL_ROOM_TOKEN_PATTERN.fullmatch(tail):
        return "", tail
    return tail.strip(), ""


def parse_manual_lesson(text: str) -> dict:
    """Разобрать «номер время предмет кабинет» в поля урока.

    Время и кабинет необязательны. При ошибке поднимается ValueError
    с причиной на русском: обработчик показывает её ученику и не сохраняет
    ничего в базу.
    """
    raw = " ".join(str(text or "").split())
    if not raw:
        raise ValueError("Пустой ввод: напишите номер, время, предмет и кабинет.")

    tokens = raw.split(" ")
    number_token = tokens[0]
    if MANUAL_NUMBER_PATTERN.fullmatch(number_token) is None:
        raise ValueError(
            "Номер урока должен быть числом от 1 до 12 — первым в строке."
        )

    number = int(number_token)
    if not 1 <= number <= MANUAL_MAX_NUMBER:
        raise ValueError(
            f"Номер урока {number} вне диапазона: допустимо от 1 до 12."
        )

    rest = tokens[1:]
    start_time = ""
    end_time = ""
    if rest and _looks_like_manual_time(rest[0]):
        time_range, error = _manual_time_range(rest[0])
        if error is not None:
            raise ValueError(error)
        start_time, end_time = time_range
        rest = rest[1:]

    subject, room = _split_manual_room(" ".join(rest))
    subject = " ".join(subject.split())
    room = " ".join(room.split())

    if not subject:
        raise ValueError(
            "Не указан предмет: добавьте название после номера и времени."
        )
    if len(subject) > MANUAL_SUBJECT_MAX_LENGTH:
        raise ValueError(
            f"Предмет длиннее {MANUAL_SUBJECT_MAX_LENGTH} символов "
            f"({len(subject)})."
        )
    if len(room) > MANUAL_ROOM_MAX_LENGTH:
        raise ValueError(
            f"Кабинет длиннее {MANUAL_ROOM_MAX_LENGTH} символов ({len(room)})."
        )

    return {
        "subject": subject,
        "number_subject": number,
        "start_time": start_time,
        "end_time": end_time,
        "room": room,
    }


def _manual_day_by_callback(data) -> str | None:
    """День из callback manual_day:<1..7>."""
    if not isinstance(data, str):
        return None
    head, separator, tail = data.partition(":")
    if head != "manual_day" or separator != ":":
        return None
    if not tail.isascii() or not tail.isdigit():
        return None
    index = int(tail)
    if not 1 <= index <= len(MANUAL_DAYS):
        return None
    return MANUAL_DAYS[index - 1][1]


def _manual_days_markup() -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(label, callback_data=f"manual_day:{index}")
        for index, (label, _day) in enumerate(MANUAL_DAYS, start=1)
    ]
    rows = [buttons[:4], buttons[4:]]
    rows.append([InlineKeyboardButton("Отмена", callback_data="manual_cancel")])
    return InlineKeyboardMarkup(rows)


def _manual_prompt(day: str) -> str:
    return (
        f"День: {day.capitalize()}.\n"
        f"{MANUAL_PROMPT}\n"
        "Время можно не указывать, кабинет — тоже."
    )


def _manual_preview_text(day: str, lesson: dict) -> str:
    parts = [day.capitalize(), f"урок {lesson['number_subject']}"]
    if lesson["start_time"] and lesson["end_time"]:
        parts.append(f"{lesson['start_time']}–{lesson['end_time']}")
    parts.append(lesson["subject"])
    if lesson["room"]:
        parts.append(f"каб. {lesson['room']}")
    return "Проверь урок:\n" + " · ".join(parts) + "\nСохранить?"


async def manual_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Первый шаг ручного добавления: выбор дня недели."""
    query = update.callback_query
    await safe_answer(query)
    context.user_data.pop("manual_day", None)
    context.user_data.pop("manual_lesson", None)
    await safe_edit(
        query,
        text="Выбери день недели для нового урока.",
        reply_markup=_manual_days_markup(),
    )
    return MANUAL_DAY


async def manual_day(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Запомнить выбранный день и попросить строку урока."""
    query = update.callback_query
    day = _manual_day_by_callback(getattr(query, "data", None))
    if day is None:
        await safe_answer(
            query, "Не удалось выбрать день. Попробуйте ещё раз.", show_alert=True
        )
        return MANUAL_DAY

    context.user_data["manual_day"] = day
    context.user_data.pop("manual_lesson", None)
    await safe_answer(query)
    await safe_edit(
        query,
        text=_manual_prompt(day),
        reply_markup=MANUAL_CANCEL_MARKUP,
    )
    return MANUAL_TEXT


async def manual_lesson_text(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    """Разобрать строку урока; при ошибке объяснить причину и повторить."""
    message = update.effective_message
    day = context.user_data.get("manual_day")
    if not day:
        await message.reply_text(
            "День не выбран. Начните заново: «Добавить урок вручную»."
        )
        return TEMPLES

    try:
        lesson = parse_manual_lesson(message.text or "")
    except ValueError as error:
        await message.reply_text(
            f"{error}\n"
            "Напиши урок ещё раз: номер время предмет кабинет. "
            "Пример: 2 08:05-08:45 История 12"
        )
        return MANUAL_TEXT

    context.user_data["manual_lesson"] = lesson
    await message.reply_text(
        _manual_preview_text(day, lesson),
        reply_markup=MANUAL_PREVIEW_MARKUP,
    )
    return MANUAL_PREVIEW


async def manual_save(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Сохранить проверенный вручную урок со status='active'."""
    query = update.callback_query
    day = context.user_data.get("manual_day")
    lesson = context.user_data.get("manual_lesson")
    if not day or not lesson:
        await safe_answer(
            query,
            "Урок не найден. Начните добавление заново.",
            show_alert=True,
        )
        return await open_schedule(update, context, answer=False)

    item = dict(lesson)
    item["day"] = day
    item.setdefault("room", "")
    try:
        await add_schedule_items([item], update.effective_user.id)
    except Exception as error:  # noqa: BLE001 — ученик должен увидеть причину
        logger.warning(
            "Не удалось сохранить урок вручную: %s", type(error).__name__
        )
        await safe_answer(
            query,
            "Не удалось сохранить урок. Попробуйте ещё раз.",
            show_alert=True,
        )
        return MANUAL_PREVIEW

    context.user_data.pop("manual_day", None)
    context.user_data.pop("manual_lesson", None)
    await safe_answer(query, "Урок добавлен в расписание.")
    return await open_schedule(update, context, answer=False)


async def manual_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Отменить ручное добавление и вернуться к расписанию."""
    query = update.callback_query
    context.user_data.pop("manual_day", None)
    context.user_data.pop("manual_lesson", None)
    await safe_answer(query, "Добавление отменено.")
    return await open_schedule(update, context, answer=False)


# async def temple_drop_foto(update: Update, context: ContextTypes.DEFAULT_TYPE):


def _encode_schedule_photo(image_bytes: bytes) -> str:
    """Привести фото к JPEG без EXIF-поворота и с разумным размером для vision API."""
    data = bytes(image_bytes)
    try:
        with Image.open(io.BytesIO(data)) as image:
            image = ImageOps.exif_transpose(image)
            if image.mode != "RGB":
                image = image.convert("RGB")
            image.thumbnail((2000, 2000), Image.Resampling.LANCZOS)
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=88, optimize=True)
            payload = buffer.getvalue()
        if payload:
            return "data:image/jpeg;base64," + base64.b64encode(payload).decode("ascii")
    except Exception:  # noqa: BLE001 — при сбое сжатия пробуем исходные байты
        logger.warning("Не удалось сжать фото расписания — отправляю исходные байты")
    mime = "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        mime = "image/webp"
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    photo = message.photo[-1]
    telegram_file = await photo.get_file()
    image_bytes = await telegram_file.download_as_bytearray()
    image_data_url = await asyncio.to_thread(_encode_schedule_photo, bytes(image_bytes))

    await message.reply_text("Принял фото, распознаю расписание…")
    try:
        added = await get_schedule_from_gpt(update.effective_user.id, image_data_url)
    except Exception as exc:  # noqa: BLE001 — распознавание может не справиться
        await message.reply_text(
            "Не смог разобрать это фото. Пришлите другой снимок или нажмите «Завершить».",
            reply_markup=_upload_markup(),
        )
        logger.warning(
            "Расписание: фото не распознано: %s: %s",
            type(exc).__name__,
            str(exc)[:200],
        )
        return TEMPLES

    await message.reply_text(
        f"Фото принято: +{added} уроков.\n"
        "Пришлите следующий скрин или нажмите «Завершить».",
        reply_markup=_upload_markup(),
    )
    return TEMPLES


async def schedule_photo_fallback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Фото вне сценария расписания обрабатываем как расписание.

    Состояние диалога живёт в памяти и теряется при перезапуске бота: без
    этого обработчика присланное после рестарта фото молча игнорируется,
    и пользователь видит «зависший» экран.
    """
    logger.info("Расписание: фото вне сценария, обрабатываю как расписание")
    return await handle_photo(update, context)


DAY_ALIASES = {
    "понедельник": "понедельник",
    "вторник": "вторник",
    "среда": "среда",
    "четверг": "четверг",
    "пятница": "пятница",
    "суббота": "суббота",
    "воскресенье": "воскресенье",
    "monday": "понедельник",
    "tuesday": "вторник",
    "wednesday": "среда",
    "thursday": "четверг",
    "friday": "пятница",
    "saturday": "суббота",
    "sunday": "воскресенье",
}
DAY_ORDER = {
    day: index
    for index, day in enumerate(
        (
            "понедельник",
            "вторник",
            "среда",
            "четверг",
            "пятница",
            "суббота",
            "воскресенье",
        )
    )
}
CLOCK_PATTERN = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _is_max_context(context) -> bool:
    from services.max_transport import MaxTransport

    bot = getattr(context, "bot", None)
    if isinstance(getattr(bot, "request", None), MaxTransport):
        return True
    bot_data = getattr(context, "bot_data", None) or {}
    return bot_data.get("deep_link_domain") == "max.ru"


def _plain_schedule_text(text: str) -> str:
    cleaned = re.sub(r"</?[a-zA-Z][^>]*>", "", str(text or ""))
    return html.unescape(cleaned)


def _text_width(text: str) -> int:
    """Длина сообщения в UTF-16 code units, как у лимита Telegram."""
    return len(text.encode("utf-16-le")) // 2


def _normalized_time(value) -> str:
    text = str(value or "").strip()
    match = CLOCK_PATTERN.fullmatch(text)
    if match is None:
        return text
    hour, minute = match.groups()
    return f"{int(hour):02d}:{minute}"


def _lesson_number(value) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _row_id(row: dict) -> int:
    try:
        return int(row.get("id") or 0)
    except (TypeError, ValueError):
        return 0


def _time_sort_key(value: str) -> tuple[int, str]:
    if not value:
        return 2, ""
    if CLOCK_PATTERN.fullmatch(value):
        return 0, value
    return 1, value


def _linked_text(text: str, prefix: str | None, row: dict) -> str:
    row_id = _row_id(row)
    if not prefix or row_id < 1:
        return text
    return f'<a href="{prefix}{row_id}">{text}</a>'


def _description_preview(value) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > 120:
        text = text[:119].rstrip() + "…"
    return html.escape(text)


ARCHIVE_HEADER = "Архив (неактивные):"
ARCHIVE_CONTINUATION = "Архив (неактивные, продолжение):"
ARCHIVED_MARK = "— неактивен"
# Telegram не умеет мелкий шрифт: ближайший аналог — курсив.
RENUMBER_NOTE = "Номера без цифры в источнике проставлены по порядку времени."


def _is_archived(row: dict) -> bool:
    """Урок в архиве; строки без статуса считаются активными."""
    return str(row.get("status") or "active").strip().lower() == "archived"


def _archive_sort_key(row: dict) -> tuple:
    day_key = str(row.get("day") or "").strip().lower()
    return (
        DAY_ORDER.get(day_key, 7),
        *_time_sort_key(row["_start_time"]),
        row["_number"] if row["_number"] is not None else 999,
        _row_id(row),
    )


def _format_archive_row(row: dict, *, subject_link_prefix: str | None) -> str:
    """Строка архива: день, сохранённый номер урока, время и пометка."""
    raw_day = str(row.get("day") or "").strip()
    day_label = DAY_ALIASES.get(raw_day.lower(), raw_day).capitalize()
    segments = []
    if day_label:
        segments.append(html.escape(day_label))
    if row["_number"] is not None:
        segments.append(f"урок {row['_number']}")
    start = row["_start_time"]
    end = row["_end_time"]
    if start and end:
        time_text = f"{start}–{end}"
    elif start:
        time_text = start
    elif end:
        time_text = f"до {end}"
    else:
        time_text = ""
    if time_text:
        segments.append(html.escape(time_text))
    segments.append(
        _linked_text(html.escape(str(row.get("subject") or "")), subject_link_prefix, row)
    )
    room = str(row.get("room") or "").strip()
    if room:
        segments.append(f"каб. {html.escape(room)}")

    lines = [f"• {' · '.join(segments)} {ARCHIVED_MARK}"]
    description = _description_preview(row.get("description"))
    if description:
        lines.append(f"     📝 {description}")
    return "\n".join(lines)


def _archive_chunks(
    rows: list[dict],
    *,
    subject_link_prefix: str | None,
    max_chars: int,
) -> list[str]:
    """Собрать блок «Архив (неактивные):» с сохранёнными номерами уроков."""
    prepared = []
    for original in rows:
        row = dict(original)
        row["_start_time"] = _normalized_time(row.get("start_time"))
        row["_end_time"] = _normalized_time(row.get("end_time"))
        row["_number"] = _lesson_number(row.get("number_subject"))
        prepared.append(row)
    prepared.sort(key=_archive_sort_key)

    chunks: list[str] = []
    current = ARCHIVE_HEADER
    for row in prepared:
        line = _format_archive_row(row, subject_link_prefix=subject_link_prefix)
        candidate = f"{current}\n{line}"
        if _text_width(candidate) <= max_chars:
            current = candidate
            continue
        if current in (ARCHIVE_HEADER, ARCHIVE_CONTINUATION):
            # Одна строка архива длиннее лимита — отдаём её целиком.
            chunks.append(candidate)
            current = ARCHIVE_CONTINUATION
            continue
        chunks.append(current)
        current = f"{ARCHIVE_CONTINUATION}\n{line}"
    if current not in (ARCHIVE_HEADER, ARCHIVE_CONTINUATION):
        chunks.append(current)
    return chunks


def _format_schedule_row(
    row: dict,
    *,
    first: bool,
    slot_number: int | None,
    subject_link_prefix: str | None,
    time_link_prefix: str | None,
) -> str:
    start = row["_start_time"]
    end = row["_end_time"]
    if start and end:
        time_text = f"{start}–{end}"
    elif start:
        time_text = start
    elif end:
        time_text = f"до {end}"
    else:
        time_text = ""

    segments = []
    if time_text:
        segments.append(
            _linked_text(html.escape(time_text), time_link_prefix, row)
        )
    subject = html.escape(str(row.get("subject") or ""))
    segments.append(_linked_text(subject, subject_link_prefix, row))
    room = str(row.get("room") or "").strip()
    if room:
        segments.append(f"каб. {html.escape(room)}")

    if first:
        prefix = f"{slot_number}. " if slot_number is not None else ""
    else:
        prefix = "• "
    lines = [prefix + " · ".join(segments)]

    description = _description_preview(row.get("description"))
    if description:
        indent = "   " if first else "     "
        lines.append(f"{indent}📝 {description}")
    return "\n".join(lines)


def _split_day(
    day_label: str, slots: list[list[str]], max_chars: int
) -> list[str]:
    """Разрезать исключительно длинный день по слотам и предметам."""
    header = f"{day_label}:"
    continuation = f"{day_label} (продолжение):"
    empty_headers = {header, continuation}
    chunks: list[str] = []
    current = header

    for slot in slots:
        slot_text = "\n".join(slot)
        candidate = f"{current}\n{slot_text}"
        if _text_width(candidate) <= max_chars:
            current = candidate
            continue

        if current not in empty_headers:
            chunks.append(current)
            current = continuation
            candidate = f"{current}\n{slot_text}"
            if _text_width(candidate) <= max_chars:
                current = candidate
                continue

        # Слот сам не поместился: переносим целые предметы, не режем HTML.
        for item_block in slot:
            candidate = f"{current}\n{item_block}"
            if _text_width(candidate) <= max_chars:
                current = candidate
                continue
            if current not in empty_headers:
                chunks.append(current)
                current = continuation
                candidate = f"{current}\n{item_block}"
                if _text_width(candidate) <= max_chars:
                    current = candidate
                    continue
            # Старые неограниченные данные могут дать одну слишком длинную
            # строку. Отправляем её целиком, не разрывая теги и не теряя текст.
            chunks.append(candidate)
            current = continuation

    if current not in empty_headers:
        chunks.append(current)
    return chunks


def render_schedule(
    items: list[dict],
    *,
    subject_link_prefix: str | None = None,
    time_link_prefix: str | None = None,
    max_chars: int = 3800,
) -> list[str]:
    """Вернуть HTML-готовые части расписания, не изменяя входные строки.

    Сначала идут активные уроки (как раньше), затем отдельным блоком
    «Архив (неактивные):» — уроки со status='archived'. Архив не участвует
    в нумерации активных: номера уроков в нём сохранены исходные.
    """
    if max_chars < 1:
        raise ValueError("max_chars должен быть положительным")
    if not items:
        return []

    active_items = [row for row in items if not _is_archived(row)]
    archived_items = [row for row in items if _is_archived(row)]

    days: dict[str, dict] = {}
    for original in active_items:
        row = dict(original)
        original_day = str(row.get("day") or "").strip()
        raw_day_key = original_day.lower()
        day_key = DAY_ALIASES.get(raw_day_key, raw_day_key)
        day_label = DAY_ALIASES.get(raw_day_key, original_day).capitalize()
        number = _lesson_number(row.get("number_subject"))
        start = _normalized_time(row.get("start_time"))
        row["_start_time"] = start
        row["_end_time"] = _normalized_time(row.get("end_time"))
        row["_number"] = number

        if start:
            slot_key = ("time", start)
        elif number is not None:
            slot_key = ("num", number)
        else:
            slot_key = ("id", _row_id(row))

        day = days.setdefault(
            day_key,
            {"label": html.escape(day_label), "slots": {}},
        )
        slot_rows = day["slots"].setdefault(slot_key, [])
        subject_key = " ".join(str(row.get("subject") or "").split()).casefold()
        duplicate_row = next(
            (
                existing
                for existing in slot_rows
                if " ".join(str(existing.get("subject") or "").split()).casefold() == subject_key
            ),
            None,
        )
        if duplicate_row is not None:
            if not duplicate_row.get("room") and row.get("room"):
                duplicate_row["room"] = row["room"]
            if not duplicate_row.get("_end_time") and row.get("_end_time"):
                duplicate_row["_end_time"] = row["_end_time"]
            continue
        slot_rows.append(row)

    day_chunks: list[str] = []
    renumbered = False
    for day_key in sorted(days, key=lambda key: (DAY_ORDER.get(key, 7), key)):
        day = days[day_key]
        slots = list(day["slots"].values())

        def slot_sort_key(slot):
            start = slot[0]["_start_time"]
            numbers = [row["_number"] for row in slot if row["_number"] is not None]
            return (
                *_time_sort_key(start),
                min(numbers, default=999),
                min(_row_id(row) for row in slot),
            )

        ordered_slots = sorted(slots, key=slot_sort_key)
        # Модель не распознала номер хотя бы одного урока — пересобираем
        # нумерацию всего дня по времени. Иначе номера остаются исходными.
        renumber_day = any(
            row["_number"] is None for slot in ordered_slots for row in slot
        )
        renumbered = renumbered or renumber_day

        rendered_slots = []
        for position, slot in enumerate(ordered_slots, start=1):
            slot.sort(
                key=lambda row: (
                    *_time_sort_key(row["_end_time"]),
                    row["_number"] or 999,
                    _row_id(row),
                )
            )
            numbers = [row["_number"] for row in slot if row["_number"] is not None]
            if renumber_day:
                # Одинаковое начало — параллельные уроки: один номер в слоте.
                slot_number = position
            else:
                unique_numbers = sorted(set(numbers))
                if len(unique_numbers) > 1:
                    logger.warning(
                        "Parallel lessons have different numbers; "
                        "day=%s start=%s numbers=%s",
                        day_key,
                        slot[0]["_start_time"],
                        unique_numbers,
                    )
                slot_number = min(numbers) if numbers else None
            rendered_slots.append(
                [
                    _format_schedule_row(
                        row,
                        first=index == 0,
                        slot_number=slot_number,
                        subject_link_prefix=subject_link_prefix,
                        time_link_prefix=time_link_prefix,
                    )
                    for index, row in enumerate(slot)
                ]
            )
        day_chunks.extend(_split_day(day["label"], rendered_slots, max_chars))

    blocks = list(day_chunks)
    if archived_items:
        blocks.extend(
            _archive_chunks(
                archived_items,
                subject_link_prefix=subject_link_prefix,
                max_chars=max_chars,
            )
        )
    if renumbered:
        # Примечание — отдельной последней строкой расписания.
        blocks.append(f"<i>{RENUMBER_NOTE}</i>")

    chunks: list[str] = []
    current = ""
    for day_chunk in blocks:
        candidate = day_chunk if not current else f"{current}\n\n{day_chunk}"
        if _text_width(candidate) <= max_chars:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = day_chunk
    if current:
        chunks.append(current)
    return chunks


MAX_SCHEDULE_DAYS = tuple(
    name for name, _ in sorted(DAY_ORDER.items(), key=lambda item: item[1])
)


def _max_day_index(day_value) -> int | None:
    canonical = DAY_ALIASES.get(str(day_value or "").strip().casefold().rstrip("."))
    if canonical is None:
        return None
    return DAY_ORDER.get(canonical)


def _max_lessons_for_day(items: list, day_index: int) -> list[dict]:
    rows = [
        row
        for row in (items or [])
        if isinstance(row, dict)
        and not _is_archived(row)
        and _max_day_index(row.get("day")) == day_index
    ]
    return sorted(rows, key=_max_lesson_sort_key)


def _max_lesson_sort_key(row: dict) -> tuple:
    start = _normalized_time(row.get("start_time")) or "99:99"
    number = _lesson_number(row.get("number_subject"))
    return (start, number if number is not None else 999, _row_id(row))


async def _show_max_schedule_screen(update: Update, context, text: str, markup) -> None:
    plain = _plain_schedule_text(text)
    query = getattr(update, "callback_query", None)
    if query is not None:
        sent = await safe_edit(query, text=plain, reply_markup=markup, parse_mode=None)
        message_obj = getattr(query, "message", None)
        message_id = (
            getattr(sent, "message_id", None)
            or getattr(sent, "id", None)
            or getattr(message_obj, "message_id", None)
            or getattr(message_obj, "id", None)
        )
    else:
        sent = await context.bot.send_message(
            chat_id=update.effective_chat.id, text=plain, reply_markup=markup
        )
        message_id = getattr(sent, "message_id", None) or getattr(sent, "id", None)
    if message_id is not None:
        context.user_data["schedule_message_id"] = int(message_id)
    await _delete_schedule_chunks(
        update, context, keep_message_id=message_id
    )


async def _open_max_schedule_days(
    update: Update, context, *, answer: bool = True
) -> int:
    query = getattr(update, "callback_query", None)
    if query is not None and answer:
        await safe_answer(query)
    items = await get_schedule_items(update.effective_user.id)
    days_present: set[int] = set()
    for row in items or []:
        if isinstance(row, dict) and not _is_archived(row):
            day_index = _max_day_index(row.get("day"))
            if day_index is not None:
                days_present.add(day_index)

    keyboard = [
        [
            InlineKeyboardButton(
                MAX_SCHEDULE_DAYS[index].capitalize(),
                callback_data=f"schday:{index}",
            )
        ]
        for index in sorted(days_present)
    ]
    keyboard.append([InlineKeyboardButton("Назад", callback_data="open_schedule")])
    keyboard.append([InlineKeyboardButton("В главное меню", callback_data="main_menu")])
    text = (
        "Расписание. Выбери день недели:"
        if days_present
        else "Расписание пока пустое."
    )
    await _show_max_schedule_screen(update, context, text, InlineKeyboardMarkup(keyboard))
    return TEMPLES


async def start_schedule_day_picker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """MAX: запуск схемы выбора урока по кнопке «Удалить предмет из расписания»."""
    return await _open_max_schedule_days(update, context, answer=True)


async def open_schedule_day_max(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """MAX: уроки выбранного дня недели кнопками."""
    query = update.callback_query
    await safe_answer(query)
    _head, _, tail = str(getattr(query, "data", "") or "").partition(":")
    day_index = int(tail) if tail.isascii() and tail.isdigit() else -1
    if not 0 <= day_index < len(MAX_SCHEDULE_DAYS):
        return await _open_max_schedule_days(update, context, answer=False)

    items = await get_schedule_items(update.effective_user.id)
    rows = _max_lessons_for_day(items, day_index)
    keyboard = []
    for position, row in enumerate(rows, start=1):
        number = _lesson_number(row.get("number_subject"))
        number_text = str(number if number is not None else position)
        subject = " ".join(str(row.get("subject") or "").split()) or "Без названия"
        if len(subject) > 36:
            subject = subject[:35].rstrip() + "…"
        start = _normalized_time(row.get("start_time"))
        label = f"{number_text}. {subject} · {start}" if start else f"{number_text}. {subject}"
        keyboard.append(
            [InlineKeyboardButton(label, callback_data=f"schitem:{_row_id(row)}")]
        )

    keyboard.append([InlineKeyboardButton("Назад", callback_data="sched_del_start")])
    keyboard.append([InlineKeyboardButton("В главное меню", callback_data="main_menu")])
    text = (
        f"{MAX_SCHEDULE_DAYS[day_index].capitalize()}\nВыберите урок:"
        if rows
        else f"{MAX_SCHEDULE_DAYS[day_index].capitalize()}\nУроков нет."
    )
    await _show_max_schedule_screen(update, context, text, InlineKeyboardMarkup(keyboard))
    return TEMPLES


async def open_subject_card_max(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """MAX: карточка выбранного урока с возвратом к списку уроков его дня."""
    from handlers.start_handler import _subject_card_text

    query = update.callback_query
    await safe_answer(query)
    lesson_id = _callback_subject_id(getattr(query, "data", None), "schitem")
    subject = (
        await get_schedule_item_by_id(update.effective_user.id, lesson_id)
        if lesson_id is not None
        else None
    )
    if subject is None:
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("К дням недели", callback_data="sched_del_start")]]
        )
        await _show_max_schedule_screen(
            update, context, "Этот урок больше не найден в расписании.", markup
        )
        return TEMPLES

    context.user_data["editing_id"] = lesson_id
    context.user_data.pop("editing_time_id", None)
    context.user_data.pop("editing_prompt_id", None)

    archived = _is_archived(subject)
    keyboard = []
    if archived:
        keyboard.append(
            [InlineKeyboardButton("Вернуть в расписание", callback_data=f"restore_subject:{lesson_id}")]
        )
    else:
        keyboard.extend(
            [
                [InlineKeyboardButton("Учить по этому предмету", callback_data=f"subj_study:{lesson_id}")],
                [InlineKeyboardButton("Изменить описание", callback_data=f"subj_desc:{lesson_id}")],
                [InlineKeyboardButton("🗑 Убрать в архив", callback_data="request_subject_deletion")],
            ]
        )
    day_index = _max_day_index(subject.get("day"))
    back_data = f"schday:{day_index}" if day_index is not None else "open_schedule"
    keyboard.append([InlineKeyboardButton("Назад", callback_data=back_data)])

    await _show_max_schedule_screen(
        update, context, _subject_card_text(subject), InlineKeyboardMarkup(keyboard)
    )
    return EDITING_DESC


async def open_archive_max(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """MAX: список архивных уроков кнопками после нажатия «Вернуть из архива»."""
    query = update.callback_query
    await safe_answer(query)
    items = await get_schedule_items(update.effective_user.id, include_archived=True)
    archived = [row for row in (items or []) if isinstance(row, dict) and _is_archived(row)]
    archived.sort(
        key=lambda row: (
            _max_day_index(row.get("day")) if _max_day_index(row.get("day")) is not None else 99,
            _max_lesson_sort_key(row),
        )
    )

    keyboard = []
    for row in archived:
        subject = " ".join(str(row.get("subject") or "").split()) or "Без названия"
        if len(subject) > 30:
            subject = subject[:29].rstrip() + "…"
        day_name = MAX_SCHEDULE_DAYS[_max_day_index(row.get("day"))].capitalize() if _max_day_index(row.get("day")) is not None else str(row.get("day") or "")
        label = f"{subject} · {day_name}" if day_name else subject
        keyboard.append(
            [InlineKeyboardButton(label, callback_data=f"restore_subject:{_row_id(row)}")]
        )

    keyboard.append([InlineKeyboardButton("Назад", callback_data="open_schedule")])
    keyboard.append([InlineKeyboardButton("В главное меню", callback_data="main_menu")])
    text = (
        "Архив уроков. Выбери предмет, чтобы вернуть его в расписание:"
        if archived
        else "Архив уроков пуст."
    )
    await _show_max_schedule_screen(update, context, text, InlineKeyboardMarkup(keyboard))
    return TEMPLES


async def open_schedule(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    answer: bool = True,
):
    query = update.callback_query
    current_message_id = None
    if query:
        if answer:
            await safe_answer(query)
        current_message_id = query.message.message_id
        old_message_id = context.user_data.get("schedule_message_id")
        if old_message_id is not None and old_message_id != current_message_id:
            await _delete_schedule_message(update, context)
        context.user_data["schedule_message_id"] = current_message_id
    await _delete_schedule_chunks(
        update, context, keep_message_id=current_message_id
    )

    schedule_lst = await get_schedule_items(
        update.effective_user.id, include_archived=True
    )
    archived_items = [item for item in schedule_lst if _is_archived(item)]
    keyboard = [
        [
            InlineKeyboardButton(
                "📅 Загрузить ещё фото", callback_data="start_schedule"
            )
        ],
        [
            InlineKeyboardButton(
                "Добавить урок вручную", callback_data="manual_add"
            )
        ],
        [InlineKeyboardButton("В главное меню", callback_data="main_menu")],
    ]
    if not schedule_lst:
        keyboard = [
            [InlineKeyboardButton("📅 Загрузить расписание", callback_data="start_schedule")],
            [InlineKeyboardButton("Добавить урок вручную", callback_data="manual_add")],
            [InlineKeyboardButton("В главное меню", callback_data="main_menu")],
        ]
        await _send_schedule_parts(
            update,
            context,
            ["Расписание пока пустое. Пришлите фото или добавьте урок вручную."],
            InlineKeyboardMarkup(keyboard),
        )
        return TEMPLES

    is_max = _is_max_context(context)
    # В MAX архив скрыт за одной кнопкой, в TG остаются кнопки у каждого урока.
    if not is_max:
        for item in archived_items:
            item_id = _row_id(item)
            if item_id < 1:
                continue
            title = " ".join(str(item.get("subject") or "").split()) or "без названия"
            if len(title) > 40:
                title = title[:39].rstrip() + "…"
            keyboard.append(
                [
                    InlineKeyboardButton(
                        f"↩ Вернуть: {title}",
                        callback_data=f"restore_subject:{item_id}",
                    )
                ]
            )
    if is_max:
        keyboard.append(
            [
                InlineKeyboardButton(
                    "Удалить предмет из расписания",
                    callback_data="sched_del_start",
                )
            ]
        )
        if archived_items:
            keyboard.append(
                [
                    InlineKeyboardButton(
                        "Вернуть из архива",
                        callback_data="open_archive",
                    )
                ]
            )
    keyboard.append(
        [
            InlineKeyboardButton(
                "Удалить всё расписание",
                callback_data="request_schedule_deletion",
            )
        ]
    )
    markup = InlineKeyboardMarkup(keyboard)

    bot_username = None
    if not is_max:
        try:
            bot_username = (await context.bot.get_me()).username
        except TelegramError as exc:
            logger.warning("Could not get bot username: %s", type(exc).__name__)

    subject_link_prefix = None
    time_link_prefix = None
    if bot_username and not is_max:
        domain = getattr(context, "bot_data", {}).get("deep_link_domain", "t.me")
        subject_link_prefix = html.escape(
            f"https://{domain}/{bot_username}?start=subject_", quote=True
        )
        time_link_prefix = html.escape(
            f"https://{domain}/{bot_username}?start=time_", quote=True
        )

    parts = render_schedule(
        schedule_lst,
        subject_link_prefix=subject_link_prefix,
        time_link_prefix=time_link_prefix,
        max_chars=3800,
    )
    if bot_username:
        footer = (
            "Нажмите на урок, чтобы учить по нему, изменить описание или убрать в архив.\n"
            "Нажмите на время, чтобы изменить его.\n"
            "Уроки из архива неактивны — вернуть их можно кнопкой «Вернуть»."
        )
        candidate = f"{parts[-1]}\n\n{footer}"
        if _text_width(candidate) <= 3800:
            parts[-1] = candidate
        else:
            parts.append(footer)

    await _send_schedule_parts(update, context, parts, markup)
    return TEMPLES


async def _delete_schedule_chunks(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    keep_message_id: int | None = None,
):
    message_ids = context.user_data.pop("schedule_chunk_ids", [])
    for message_id in message_ids:
        if message_id == keep_message_id:
            continue
        try:
            await context.bot.delete_message(
                chat_id=update.effective_chat.id,
                message_id=message_id,
            )
        except TelegramError as exc:
            logger.warning(
                "Could not delete schedule chunk %s: %s",
                message_id,
                type(exc).__name__,
            )


async def _send_schedule_parts(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    parts: list[str],
    markup: InlineKeyboardMarkup,
):
    """Отправить части по порядку и поместить клавиатуру на последнюю."""
    query = update.callback_query
    is_max = _is_max_context(context)
    parse_mode = None if is_max else "HTML"
    chunk_ids = []
    first_message_id = None
    for index, raw_text in enumerate(parts):
        text = _plain_schedule_text(raw_text) if is_max else raw_text
        is_last = index == len(parts) - 1
        reply_markup = markup if is_last else None
        if index == 0 and query:
            message = await safe_edit(
                query,
                text=text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
            )
            first_message_id = getattr(message, "message_id", None) or getattr(
                getattr(query, "message", None), "message_id", None
            )
        elif index == 0:
            message = await update.effective_message.reply_text(
                text=text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
            )
            first_message_id = getattr(message, "message_id", None)
        else:
            message = await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
            )
            message_id = getattr(message, "message_id", None)
            if message_id is not None:
                chunk_ids.append(message_id)

    if first_message_id is not None:
        context.user_data["schedule_message_id"] = first_message_id
    context.user_data["schedule_chunk_ids"] = chunk_ids


async def _delete_schedule_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    message_id = context.user_data.pop("schedule_message_id", None)
    if message_id is None:
        return

    try:
        await context.bot.delete_message(
            chat_id=update.effective_chat.id,
            message_id=message_id,
        )
    except TelegramError:
        logger.warning(
            "Could not delete schedule message %s in chat %s",
            message_id,
            update.effective_chat.id,
            exc_info=True,
        )


async def request_schedule_deletion(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await safe_answer(query)
    keyboard = [
        [
            InlineKeyboardButton(
                "Да, удалить всё", callback_data="confirm_schedule_deletion"
            )
        ],
        [InlineKeyboardButton("Отмена", callback_data="cancel_schedule_deletion")],
    ]
    await safe_edit(
        query,
        text=(
            "Вы уверены, что хотите удалить всё своё расписание вместе "
            "с архивом? Это действие нельзя отменить."
        ),
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return TEMPLES


async def confirm_schedule_deletion(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await delete_schedule_items(update.effective_user.id)
    await safe_answer(query, "Расписание удалено.")
    return await _show_schedule_upload(
        query,
        text="Расписание удалено. Отправьте новое расписание.",
    )


async def cancel_schedule_deletion(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    return await open_schedule(update, context)


async def request_subject_deletion(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await safe_answer(query)

    subject_id = context.user_data.get("editing_id")
    if subject_id is None:
        await safe_edit(query, "Сначала выберите предмет из расписания.")
        return EDITING_DESC

    subject = await get_schedule_item_by_id(update.effective_user.id, subject_id)
    if subject is None:
        context.user_data.pop("editing_id", None)
        context.user_data.pop("editing_prompt_id", None)
        await safe_edit(query, "Этот предмет уже отсутствует в расписании.")
        return TEMPLES

    if _is_archived(subject):
        await safe_edit(
            query,
            "Этот урок уже в архиве — верните его кнопкой «Вернуть в расписание».",
        )
        return TEMPLES

    keyboard = [
        [
            InlineKeyboardButton(
                "Да, убрать в архив",
                callback_data="confirm_subject_deletion",
            )
        ],
        [
            InlineKeyboardButton(
                "Отмена",
                callback_data="cancel_subject_deletion",
            )
        ],
    ]
    await safe_edit(
        query,
        text=(
            f"Убрать предмет «{subject['subject']}» в архив? "
            "Урок останется внизу расписания как неактивный, "
            "и его можно будет вернуть. Номера уроков сохранятся."
        ),
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return EDITING_DESC


async def confirm_subject_deletion(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    subject_id = context.user_data.get("editing_id")
    if subject_id is None:
        await safe_answer(
            query,
            "Сначала выберите предмет из расписания.",
            show_alert=True,
        )
        return EDITING_DESC

    archived = await archive_schedule_item(update.effective_user.id, subject_id)
    context.user_data.pop("editing_id", None)
    context.user_data.pop("editing_prompt_id", None)

    if not archived:
        await safe_answer(
            query,
            "Этот предмет уже отсутствует в расписании.",
            show_alert=True,
        )
        await safe_edit(query, "Этот предмет уже отсутствует в расписании.")
        return TEMPLES

    await safe_answer(query, "Предмет убран в архив.")
    await _delete_schedule_message(update, context)
    return await main_menu(update, context)


async def cancel_subject_deletion(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    return await open_schedule(update, context)


def _callback_subject_id(data, prefix: str) -> int | None:
    """Достать ID урока из callback вида prefix:123."""
    if not isinstance(data, str):
        return None
    head, separator, tail = data.partition(":")
    if head != prefix or separator != ":":
        return None
    if not tail.isascii() or not tail.isdigit():
        return None
    subject_id = int(tail)
    if subject_id < 1 or subject_id > 9_223_372_036_854_775_807:
        return None
    return subject_id


async def restore_subject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Вернуть архивный урок в активное расписание."""
    query = update.callback_query
    subject_id = _callback_subject_id(
        getattr(query, "data", None), "restore_subject"
    )
    if subject_id is None:
        await safe_answer(query, "Ссылка на урок повреждена.", show_alert=True)
        return TEMPLES

    restored = await restore_schedule_item(update.effective_user.id, subject_id)
    context.user_data.pop("editing_id", None)
    context.user_data.pop("editing_prompt_id", None)

    if not restored:
        await safe_answer(
            query,
            "Этот урок не найден в архиве.",
            show_alert=True,
        )
        return await open_schedule(update, context, answer=False)

    await safe_answer(query, "Урок возвращён в расписание.")
    return await open_schedule(update, context, answer=False)


async def save_subject_description(update: Update, context: ContextTypes.DEFAULT_TYPE):
    subject_id = context.user_data.get("editing_id")
    if subject_id is None:
        await update.effective_message.reply_text("Сначала выберите предмет в расписании.")
        return EDITING_DESC

    description = update.effective_message.text.strip()
    if not description:
        await update.effective_message.reply_text("Описание не может быть пустым.")
        return EDITING_DESC
    if len(description) > 1000:
        await update.effective_message.reply_text(
            "Описание должно быть не длиннее 1000 символов."
        )
        return EDITING_DESC

    saved = await update_subject_description(
        update.effective_user.id, subject_id, description
    )
    if not saved:
        await update.effective_message.reply_text(
            "Предмет больше не найден, описание не сохранено."
        )
        context.user_data.pop("editing_id", None)
        context.user_data.pop("editing_prompt_id", None)
        return await main_menu(update, context)

    await update.effective_message.reply_text("Описание предмета сохранено.")
    await _delete_schedule_message(update, context)
    context.user_data.pop("editing_id", None)
    context.user_data.pop("editing_prompt_id", None)
    return await main_menu(update, context)


def _parse_time_range(text: str):
    match = TIME_RANGE_PATTERN.fullmatch(text)
    if match is None:
        return None

    start_hour, start_minute, end_hour, end_minute = map(int, match.groups())
    start_total = start_hour * 60 + start_minute
    end_total = end_hour * 60 + end_minute
    if start_total >= end_total:
        return None

    return (
        f"{start_hour:02d}:{start_minute:02d}",
        f"{end_hour:02d}:{end_minute:02d}",
    )


async def save_subject_time(update: Update, context: ContextTypes.DEFAULT_TYPE):
    subject_id = context.user_data.get("editing_time_id")
    if subject_id is None:
        await update.effective_message.reply_text(
            "Сначала нажмите на время урока в расписании."
        )
        return EDITING_DESC

    time_range = _parse_time_range(update.effective_message.text.strip())
    if time_range is None:
        await update.effective_message.reply_text(
            "Введите начало и конец урока, например 09:00-09:45. "
            "Начало должно быть раньше конца."
        )
        return EDITING_DESC

    start_time, end_time = time_range
    saved = await update_subject_time(
        update.effective_user.id,
        subject_id,
        start_time,
        end_time,
    )
    await _delete_schedule_message(update, context)
    context.user_data.pop("editing_time_id", None)
    context.user_data.pop("editing_prompt_id", None)

    if not saved:
        await update.effective_message.reply_text(
            "Этот урок больше не найден в расписании."
        )
        return await main_menu(update, context)

    await update.effective_message.reply_text("Время урока сохранено.")
    return await main_menu(update, context)


async def save_schedule_edit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("editing_time_id") is not None:
        return await save_subject_time(update, context)
    return await save_subject_description(update, context)


async def ya_angl(update: Update, context: ContextTypes.DEFAULT_TYPE, subj):
    await context.bot.send_message(
        chat_id=update.effective_user.id, text="Я английский" + subj
    )
