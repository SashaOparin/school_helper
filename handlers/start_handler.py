import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from config.states import EDITING_DESC, GET_CLASS
from db.schedule_crud import get_schedule_item_by_id
from db.users_crud import create_user, get_user
from handlers.main_menu_handlers import main_menu

logger = logging.getLogger(__name__)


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


async def _start_subject_edit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Открывает редактирование предмета по ссылке; False означает обычный /start."""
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
    prompt_message = await context.bot.send_message(
        chat_id=update.effective_user.id,
        text=f"Напиши новое описание для «{subject['subject']}».",
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "Удалить предмет",
                        callback_data="request_subject_deletion",
                    )
                ]
            ]
        ),
    )

    # Эти ID нужны обработчикам, которые сохраняют описание или удаляют предмет.
    context.user_data["editing_id"] = subject_id
    context.user_data["editing_prompt_id"] = prompt_message.message_id
    return True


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
        return EDITING_DESC
    if link_type == "time" and await _start_time_edit(update, context):
        return EDITING_DESC

    # Если это обычный /start (или ссылка не сработала), показываем меню/регистрацию.
    await _clear_editing_prompt(update, context)
    user = await get_user(update.effective_user.id)
    if user is None:
        await create_user(update.effective_user.id, update.effective_user.username)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=(
                f"Привет, {update.effective_user.first_name}\n"
                "В каком ты классе учишься?"
            ),
        )
        return GET_CLASS

    # Берём класс из текущего сеанса, а если его нет — из базы.
    class_user = context.user_data.get("class_user") or user["class"]
    if class_user is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Кажется, мы не знаем, в каком ты классе. Пожалуйста, укажи его.",
        )
        return GET_CLASS

    context.user_data["class_user"] = class_user
    return await main_menu(update, context)
