import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from config.states import EDITING_DESC, GET_CLASS, MAIN_MENU
from db.schedule_crud import get_schedule_item_by_id
from db.users_crud import (
    create_user,
    get_user,
    is_onboarding_done,
    normalize_first_name,
    set_first_name,
)
from handlers.main_menu_handlers import main_menu
from handlers.onboarding import show_onboarding
from handlers.ui import safe_answer

logger = logging.getLogger(__name__)

HOMEWORK_LIMIT = 200


def _parse_schedule_item_id(args, link_type):
    """Возвращает ID из ссылки вида subject_123 или time_123."""
    if not args:
        return None

    # Сначала проверяем, что ссылка ведёт к предмету или его времени.
    prefix, separator, id_text = args[0].partition("_")
    if prefix != link_type or separator != "_":
        return None

    # ID должен состоять только из обычных цифр: без знака и букв.
    if not id_text.isascii() or not id_text.isdigit():
        return None

    # Превращаем текст в число. Очень длинный текст Python тоже может отклонить.
    try:
        subject_id = int(id_text)
    except ValueError:
        return None

    # В базе ID — положительное целое число, помещающееся в SQLite.
    if subject_id < 1:
        return None
    if subject_id > 9_223_372_036_854_775_807:
        return None

    return subject_id


async def _delete_message_if_possible(bot, chat_id, message_id):
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except TelegramError:
        # Если удалить сообщение не получилось, записываем ошибку и продолжаем работу.
        logger.warning(
            "Could not delete message %s in chat %s",
            message_id,
            chat_id,
            exc_info=True,
        )


async def _clear_editing_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Сбрасываем старый режим редактирования, чтобы он не мешал новому /start.
    prompt_message_id = context.user_data.pop("editing_prompt_id", None)
    context.user_data.pop("editing_id", None)
    context.user_data.pop("editing_time_id", None)
    if prompt_message_id is None:
        return

    await _delete_message_if_possible(
        context.bot,
        update.effective_user.id,
        prompt_message_id,
    )


def _homework_preview(value, limit: int = HOMEWORK_LIMIT) -> str:
    """Сжать описание предмета в одну строку не длиннее limit символов."""
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def _is_archived(subject: dict) -> bool:
    """Урок в архиве; строки без статуса считаются активными."""
    return str(subject.get("status") or "active").strip().lower() == "archived"


def _subject_card_markup(
    subject_id: int, *, archived: bool = False
) -> InlineKeyboardMarkup:
    """Карточка предмета: учёба, редактирование описания, архив.

    У архивного урока нет «Учить по этому предмету» — он неактивен,
    вместо действий остаётся возврат в расписание.
    """
    if archived:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "Вернуть в расписание",
                        callback_data=f"restore_subject:{subject_id}",
                    )
                ],
                [InlineKeyboardButton("Назад", callback_data="open_schedule")],
            ]
        )
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Учить по этому предмету",
                    callback_data=f"subj_study:{subject_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    "Изменить описание",
                    callback_data=f"subj_desc:{subject_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    # Подпись оставлена прежней: на неё опираются старые
                    # сценарии, а смысл («в архив») раскрывает подтверждение.
                    "🗑 Убрать в архив",
                    callback_data="request_subject_deletion",
                )
            ],
            [InlineKeyboardButton("Назад", callback_data="open_schedule")],
        ]
    )


def _subject_card_text(subject: dict) -> str:
    """Текст карточки: название предмета и домашнее задание, если оно есть."""
    lines = [f"Предмет: «{subject['subject']}»"]
    if _is_archived(subject):
        lines.append(
            "Урок в архиве: в расписании он неактивен и показан внизу списка."
        )
    homework = _homework_preview(subject.get("description"))
    if homework:
        lines.append(f"Домашнее задание: {homework}")
    lines.append("Выберите действие.")
    return "\n".join(lines)


def _subject_id_from_callback(data, prefix: str) -> int | None:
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


async def _start_subject_edit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Открывает карточку предмета по ссылке; False означает обычный /start."""
    subject_id = _parse_schedule_item_id(context.args, "subject")
    if subject_id is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Ссылка на предмет повреждена или устарела.",
        )
        return False

    subject = await get_schedule_item_by_id(update.effective_user.id, subject_id)
    if subject is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Этот предмет больше не найден в расписании.",
        )
        return False

    await _clear_editing_prompt(update, context)
    card_message = await context.bot.send_message(
        chat_id=update.effective_user.id,
        text=_subject_card_text(subject),
        reply_markup=_subject_card_markup(
            subject_id, archived=_is_archived(subject)
        ),
    )

    # Эти ID нужны обработчикам, которые сохраняют описание или удаляют предмет.
    context.user_data["editing_id"] = subject_id
    context.user_data["editing_prompt_id"] = card_message.message_id
    return True


async def edit_subject_description(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    """Явный вход в редактирование описания из карточки предмета."""
    query = update.callback_query
    if query is not None:
        await safe_answer(query)

    subject_id = _subject_id_from_callback(
        getattr(query, "data", None), "subj_desc"
    )
    subject = (
        await get_schedule_item_by_id(update.effective_user.id, subject_id)
        if subject_id is not None
        else None
    )
    if subject is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Этот предмет больше не найден в расписании.",
        )
        return MAIN_MENU

    # Убираем старую карточку-подсказку, чтобы в чате не было двух экранов.
    await _clear_editing_prompt(update, context)
    # Архивный урок нельзя архивировать повторно — предлагаем вернуть его.
    extra_button = (
        InlineKeyboardButton(
            "Вернуть в расписание",
            callback_data=f"restore_subject:{subject_id}",
        )
        if _is_archived(subject)
        else InlineKeyboardButton(
            "Удалить (в архив)",
            callback_data="request_subject_deletion",
        )
    )
    prompt_message = await context.bot.send_message(
        chat_id=update.effective_user.id,
        text=f"Напиши новое описание для «{subject['subject']}».",
        reply_markup=InlineKeyboardMarkup([[extra_button]]),
    )
    context.user_data["editing_id"] = subject_id
    context.user_data["editing_prompt_id"] = prompt_message.message_id
    return EDITING_DESC


async def _start_time_edit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    subject_id = _parse_schedule_item_id(context.args, "time")
    if subject_id is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Ссылка на время урока повреждена или устарела.",
        )
        return False

    subject = await get_schedule_item_by_id(update.effective_user.id, subject_id)
    if subject is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Этот урок больше не найден в расписании.",
        )
        return False

    await _clear_editing_prompt(update, context)
    prompt_message = await context.bot.send_message(
        chat_id=update.effective_user.id,
        text=(
            f"Введи новое время для «{subject['subject']}» "
            "(начало и конец, например 09:00-09:45)."
        ),
    )
    context.user_data["editing_time_id"] = subject_id
    context.user_data["editing_prompt_id"] = prompt_message.message_id
    return True


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Убираем из чата команду /start, если Telegram передал её как сообщение.
    if update.message is not None:
        await _delete_message_if_possible(
            context.bot,
            update.effective_chat.id,
            update.message.message_id,
        )

    # Ссылки из расписания открывают редактирование названия или времени урока.
    link_type = None
    if context.args:
        if context.args[0].startswith("subject_"):
            link_type = "subject"
        elif context.args[0].startswith("time_"):
            link_type = "time"

    if link_type == "subject" and await _start_subject_edit(update, context):
        return MAIN_MENU
    if link_type == "time" and await _start_time_edit(update, context):
        return EDITING_DESC

    # Если это обычный /start (или ссылка не сработала), показываем меню/регистрацию.
    await _clear_editing_prompt(update, context)
    first_name = normalize_first_name(
        getattr(update.effective_user, "first_name", "")
    )
    user = await get_user(update.effective_user.id)
    if user is None:
        await create_user(update.effective_user.id, update.effective_user.username)
        await set_first_name(update.effective_user.id, first_name)
        greeting = f"Привет, {first_name}!" if first_name else "Привет!"
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"{greeting} В каком ты классе учишься?",
        )
        return GET_CLASS

    if first_name:
        await set_first_name(update.effective_user.id, first_name)
    saved_name = first_name or user.get("first_name") or ""
    if saved_name:
        context.user_data["first_name"] = saved_name

    # Берём класс из текущего сеанса, а если его нет — из базы.
    class_user = context.user_data.get("class_user") or user["class"]
    if class_user is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Кажется, мы не знаем, в каком ты классе. Пожалуйста, укажи его.",
        )
        return GET_CLASS

    context.user_data["class_user"] = class_user
    # Нового ученика после класса ведём в онбординг, а не сразу в меню.
    if not await is_onboarding_done(update.effective_user.id):
        return await show_onboarding(update, context)
    return await main_menu(update, context)
