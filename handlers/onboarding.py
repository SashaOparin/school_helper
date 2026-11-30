"""Онбординг ученика: класс → «Что дальше» → расписание или предметы → меню.

Экран загрузки расписания не дублируется: onb_schedule вызывает существующий
обработчик handlers.schedule.start_schedule.

Список предметов хранится в context.user_data["subject_list"], а callback_data
кнопки содержит только индекс (subj_t:<индекс>): у названий предметов нет
лимита 64 байта, у callback_data он есть.
"""

import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from config.states import ADD_SUBJECT, ONBOARDING, SUBJECTS_SETUP
from db import subjects_crud
from db.users_crud import mark_onboarding_done
from handlers.main_menu_handlers import main_menu
from handlers.ui import safe_answer, safe_edit

logger = logging.getLogger(__name__)

MAX_SUBJECT_LENGTH = 50
# Ограничение Telegram на текст кнопки — 64 символа.
MAX_BUTTON_TEXT_LENGTH = 60


ONBOARDING_TEXT = (
    "Что дальше?\n\n"
    "• Расписание — бот будет знать твои уроки и покажет их в любой момент.\n"
    "• Предметы с учебниками — по ним будем готовиться к контрольным "
    "и викторинам.\n\n"
    "Можно пропустить: расписание и предметы всегда доступны в «Настройках»."
)

SUBJECTS_TEXT = (
    "Предметы с учебниками\n\n"
    "Здесь предметы из твоего расписания. Оставь ✅ у тех, по которым есть "
    "учебники, и сними галочку с остальных — их не будем предлагать "
    "для подготовки.\n\n"
    "Если предмета нет в списке, добавь его кнопкой «Добавить предмет»."
)

EMPTY_SUBJECTS_TEXT = (
    "Сначала загрузи расписание — из него появятся предметы.\n\n"
    "Если предмета нет в расписании, его можно добавить вручную."
)


async def _send_or_edit(update: Update, context: ContextTypes.DEFAULT_TYPE, text, markup):
    """Кнопочные экраны перерисовывают сообщение, а /start — присылает новое."""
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


def _subjects_markup(subjects, enabled_subjects) -> InlineKeyboardMarkup:
    enabled = {name.casefold() for name in enabled_subjects}
    keyboard = []
    for index, subject in enumerate(subjects):
        mark = "✅" if subject.casefold() in enabled else "⬜"
        label = f"{mark} {subject}"
        if len(label) > MAX_BUTTON_TEXT_LENGTH:
            label = label[: MAX_BUTTON_TEXT_LENGTH - 1] + "…"
        keyboard.append(
            [InlineKeyboardButton(label, callback_data=f"subj_t:{index}")]
        )
    keyboard.append(
        [InlineKeyboardButton("Добавить предмет", callback_data="subj_add")]
    )
    keyboard.append([InlineKeyboardButton("Готово", callback_data="subj_done")])
    return InlineKeyboardMarkup(keyboard)


def _empty_subjects_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Загрузить расписание", callback_data="onb_schedule")],
            [InlineKeyboardButton("Добавить предмет", callback_data="subj_add")],
            [InlineKeyboardButton("Готово", callback_data="subj_done")],
        ]
    )


async def show_onboarding(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Экран «Что дальше» после ввода класса."""
    keyboard = [
        [InlineKeyboardButton("Загрузить расписание", callback_data="onb_schedule")],
        [InlineKeyboardButton("Предметы с учебниками", callback_data="onb_subjects")],
        [InlineKeyboardButton("Пропустить", callback_data="onb_skip")],
    ]
    await _send_or_edit(update, context, ONBOARDING_TEXT, InlineKeyboardMarkup(keyboard))
    return ONBOARDING


async def onb_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Передаёт управление существующему экрану загрузки расписания."""
    # Импорт внутри функции: handlers.schedule импортирует главное меню,
    # чтобы не было цикла импортов на уровне модулей.
    from handlers.schedule import start_schedule

    # Выбор расписания завершает онбординг: экран загрузки существующий,
    # а его кнопка «Завершить» уже ведёт в главное меню.
    await mark_onboarding_done(update.effective_user.id)
    context.user_data.pop("subject_list", None)
    return await start_schedule(update, context)


async def open_subjects(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Экран «Предметы с учебниками»: список с галочками."""
    user_id = update.effective_user.id
    subjects = await subjects_crud.get_subjects(user_id)
    context.user_data["subject_list"] = subjects

    if not subjects:
        await _send_or_edit(
            update, context, EMPTY_SUBJECTS_TEXT, _empty_subjects_markup()
        )
        return SUBJECTS_SETUP

    enabled = await subjects_crud.get_enabled(user_id)
    await _send_or_edit(
        update, context, SUBJECTS_TEXT, _subjects_markup(subjects, enabled)
    )
    return SUBJECTS_SETUP


async def toggle_subject(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Переключает отметку предмета и перерисовывает тот же экран."""
    query = update.callback_query
    user_id = update.effective_user.id

    subject_list = context.user_data.get("subject_list")
    if not subject_list:
        subject_list = await subjects_crud.get_subjects(user_id)
        context.user_data["subject_list"] = subject_list

    _, _, index_text = query.data.partition(":")
    if not index_text.isdigit() or int(index_text) >= len(subject_list):
        await safe_answer(
            query,
            "Список обновился. Открой «Предметы с учебниками» заново.",
            show_alert=True,
        )
        return SUBJECTS_SETUP

    subject = subject_list[int(index_text)]
    await subjects_crud.toggle(user_id, subject)

    subjects = await subjects_crud.get_subjects(user_id)
    context.user_data["subject_list"] = subjects
    enabled = await subjects_crud.get_enabled(user_id)

    await safe_answer(query)
    await safe_edit(query, SUBJECTS_TEXT, reply_markup=_subjects_markup(subjects, enabled))
    return SUBJECTS_SETUP


async def add_subject_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Просит название предмета текстом."""
    query = update.callback_query
    await safe_answer(query)
    if query.message is not None:
        context.user_data["subj_prompt_id"] = query.message.message_id
    await safe_edit(
        query,
        text=(
            "Напиши название предмета одним сообщением, например: Физика.\n"
            f"Не больше {MAX_SUBJECT_LENGTH} символов."
        ),
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("Назад", callback_data="subj_open")]]
        ),
    )
    return ADD_SUBJECT


def _clean_subject(text) -> str:
    return " ".join(str(text or "").split())


def _subject_error(subject: str):
    """Возвращает текст ошибки или None, если название выглядит нормально."""
    if not subject:
        return "Название пустое. Напиши предмет текстом, например: Физика."
    if len(subject) > MAX_SUBJECT_LENGTH:
        return (
            f"Слишком длинное название. Нужно не больше {MAX_SUBJECT_LENGTH} символов."
        )
    if not any(char.isalpha() for char in subject):
        return "Не понял название. Напиши предмет словами, например: Физика."
    return None


async def add_subject_save(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Проверяет введённое название, сохраняет и возвращает список предметов."""
    user_id = update.effective_user.id
    subject = _clean_subject(update.effective_message.text)
    error = _subject_error(subject)
    if error is not None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=error,
        )
        return ADD_SUBJECT

    added = await subjects_crud.add_subject(user_id, subject)
    subjects = await subjects_crud.get_subjects(user_id)
    context.user_data["subject_list"] = subjects
    enabled = await subjects_crud.get_enabled(user_id)

    text = SUBJECTS_TEXT
    if not added:
        text = f"«{subject}» уже есть в списке.\n\n{text}"

    markup = _subjects_markup(subjects, enabled)
    prompt_id = context.user_data.pop("subj_prompt_id", None)
    if prompt_id is not None:
        try:
            await context.bot.edit_message_text(
                chat_id=update.effective_chat.id,
                message_id=prompt_id,
                text=text,
                reply_markup=markup,
            )
            return SUBJECTS_SETUP
        except TelegramError:
            logger.warning("Не удалось обновить экран предметов", exc_info=True)

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=text,
        reply_markup=markup,
    )
    return SUBJECTS_SETUP


async def finish_onboarding(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Завершает онбординг и ведёт в главное меню."""
    query = update.callback_query
    if query is not None:
        await safe_answer(query)
    await mark_onboarding_done(update.effective_user.id)
    context.user_data.pop("subject_list", None)
    context.user_data.pop("subj_prompt_id", None)
    return await main_menu(update, context)
