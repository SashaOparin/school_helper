import logging
from sqlite3 import Error as SQLiteError

from telegram import (
    Update,
    ReplyKeyboardRemove,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    ContextTypes,
)
from config.settings import is_admin
from config.states import GET_CLASS, MAIN_MENU, SETTINGS

# from ..config.states import GET_CLASS, MAIN_MENU, SETTINGS
from db.users_crud import (
    get_user,
    is_onboarding_done,
    normalize_first_name,
    set_first_name,
    update_user,
)
from handlers.nav import MENU, push
from handlers.ui import clear_screen_photos, safe_answer, safe_edit
from services.default_textbooks import give_default_books
import re
from db.schedule_crud import get_schedule_items
from services.default_textbooks import give_default_books

logger = logging.getLogger(__name__)


# --------------------------------------------------------
TOPIC_BUTTON = "Над чем поработаем сегодня?"
SETTINGS_BUTTON = "Настройки"
HELP_BUTTON = "Помощь"
RESTART_BUTTON = "Начать заново"


def reply_keyboard() -> ReplyKeyboardMarkup:
    """Устаревшая reply-клавиатура: оставлена только для совместимости.

    Не вызывается ни из одного обработчика — вся навигация inline.
    """
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(TOPIC_BUTTON)],
            [KeyboardButton(SETTINGS_BUTTON), KeyboardButton(HELP_BUTTON)],
            [KeyboardButton(RESTART_BUTTON)],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Выберите действие",
    )


def inline_menu(schedule_exists: bool = False) -> InlineKeyboardMarkup:
    """Главное inline-меню: учёба, расписание и настройки."""
    schedule_row = (
        InlineKeyboardButton("📅 Моё расписание", callback_data="open_schedule", style="success")
        if schedule_exists
        else InlineKeyboardButton("📅 Добавить расписание", callback_data="start_schedule", style="success")
    )
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    TOPIC_BUTTON, callback_data="topic_start", style="primary"
                )
            ],
            [schedule_row],
            [InlineKeyboardButton(SETTINGS_BUTTON, callback_data="settings_menu")],
        ]
    )


async def get_users_class(update: Update, context: ContextTypes.DEFAULT_TYPE):
    class_user = (update.effective_message.text or "").strip()
    first_name = normalize_first_name(
        getattr(update.effective_user, "first_name", "")
    )
    if first_name:
        await set_first_name(update.effective_user.id, first_name)
        context.user_data["first_name"] = first_name
    allowed_classes = {str(n) for n in range(1, 12)}
    if class_user in allowed_classes:
        class_num = int(class_user)
        await update_user(update.effective_user.id, class_num)
        context.user_data["class_user"] = class_num
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"Информация о тебе: {update.effective_user.full_name} {class_num} класс",
        )
        if not await is_onboarding_done(update.effective_user.id):
            # Импорт внутри функции: онбординг сам импортирует главное меню.
            from handlers.onboarding import show_onboarding

            return await show_onboarding(update, context)
        return await main_menu(update, context)
    else:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Неверный формат класса. Напиши только номер класса без букв или нет такого класса.",
        )
        return GET_CLASS


# ----------------------------------------------------------------------------------------


HELP_TEXT = (
    "Я помогу подготовиться к урокам: викторины по темам учебника, "
    "вопросы для контрольной и ответы Ассистента.\n"
    "В «Настройках» можно загрузить расписание; учебники добавляет администратор.\n\n"
    "Команды:\n"
    "/start — начать работу;\n"
    "/menu — открыть главное меню;\n"
    "/help — показать эту справку."
)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Показать справку и inline-меню под ней."""
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=HELP_TEXT,
        reply_markup=inline_menu(),
    )
    return MAIN_MENU


async def main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    push(update, context, MENU)
    try:
        await give_default_books(update.effective_user.id)
    except SQLiteError:
        logger.warning("Не удалось выдать учебники по умолчанию", exc_info=True)

    await clear_screen_photos(context)
    # Убираем старую reply-клавиатуру, если она осталась в клиенте от прошлых версий.
    if not context.user_data.get("reply_kb_removed"):
        context.user_data["reply_kb_removed"] = True
        try:
            await context.bot.send_message(
                update.effective_chat.id,
                "Меню ниже — кнопками в сообщении.",
                reply_markup=ReplyKeyboardRemove(),
            )
        except Exception:  # noqa: BLE001 — убрать клавиатуру не критично
            pass
    schedule_items = await get_schedule_items(update.effective_user.id)
    markup = inline_menu(bool(schedule_items))
    query = update.callback_query
    schedule_message_id = context.user_data.get("schedule_message_id")
    if (
        query
        and query.message
        and query.message.message_id == schedule_message_id
    ):
        context.user_data.pop("schedule_message_id", None)

    preserve_callback_message = context.user_data.pop("preserve_callback_message", False)
    if query and query.data[-1] != "." and not preserve_callback_message:
        await safe_edit(
            query,
            text="Выберите, что вы хотите сделать.",
            reply_markup=markup,
        )
    else:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Выберите, что вы хотите сделать",
            reply_markup=markup,
        )
    return MAIN_MENU


# -----------------------------------------------------------------------------
async def settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Подменю «Настройки»: расписание, предметы, смена класса."""
    query = update.callback_query
    if query is not None and query.message is None:
        # Callback без сообщения некорректен; текстовая кнопка разрешена.
        return SETTINGS
    if query is not None:
        await safe_answer(query)
    push(update, context, MENU)
    user = await get_user(update.effective_user.id)
    class_user = context.user_data.get("class_user") or (user or {}).get("class")
    schedule_items = await get_schedule_items(update.effective_user.id)

    keyboard = []
    if schedule_items:
        keyboard.append(
            [InlineKeyboardButton("Моё расписание", callback_data="open_schedule", style="success")]
        )
    else:
        keyboard.append(
            [InlineKeyboardButton("Добавить расписание", callback_data="start_schedule", style="success")]
        )
    keyboard.append(
        [InlineKeyboardButton("Предметы с учебниками", callback_data="subj_open")]
    )
    if is_admin(update.effective_user.id):
        keyboard.append(
            [InlineKeyboardButton("Загрузить учебник", callback_data="book_start")]
        )
    keyboard.append(
        [InlineKeyboardButton("Мои учебники", callback_data="book_list")]
    )
    keyboard.append(
        [InlineKeyboardButton("Начать заново", callback_data="restart_dialog")]
    )
    keyboard.append([InlineKeyboardButton("Поменять класс", callback_data="change_class")])
    # Настройки — верхний уровень: «В меню» и есть возврат, отдельный «Назад»
    # вёл в ту же точку и только путал.
    keyboard.append(
        [InlineKeyboardButton("В меню", callback_data="main_menu")]
    )
    markup = InlineKeyboardMarkup(keyboard)

    if class_user:
        text = f"Настройки. Ваш класс: {class_user}.\nВыберите раздел."
    else:
        text = "Настройки.\nВыберите раздел."

    if query is not None:
        await safe_edit(query, text=text, reply_markup=markup)
    else:
        await context.bot.send_message(
            chat_id=update.effective_chat.id, text=text, reply_markup=markup
        )
    return SETTINGS


# -----------------------------------------------------------------------------
async def topic_stub(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Временная заглушка вместо выбора темы (экран появится в T-13)."""
    query = update.callback_query
    await safe_answer(query)
    keyboard = [[InlineKeyboardButton("В главное меню", callback_data="main_menu")]]
    await safe_edit(
        query,
        text=(
            "Выбор темы появится в следующем обновлении. "
            "Пока настрой расписание и предметы в настройках."
        ),
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return MAIN_MENU


# -----------------------------------------------------------------------------------
def reply_button_handlers():
    """Обработчики постоянных текстовых кнопок для всех состояний."""
    from telegram.ext import MessageHandler, filters
    from handlers.topic_menu import open_topics

    return [
        MessageHandler(
            filters.Regex(f"^{re.escape(TOPIC_BUTTON)}$"), open_topics
        ),
        MessageHandler(
            filters.Regex(f"^{re.escape(SETTINGS_BUTTON)}$"), settings
        ),
        MessageHandler(filters.Regex(f"^{re.escape(HELP_BUTTON)}$"), help_command),
        MessageHandler(filters.Regex(f"^{re.escape(RESTART_BUTTON)}$"), restart_dialog),
    ]


async def restart_dialog(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«Начать заново»: сбрасывает диалог и показывает меню с клавиатурой."""
    from handlers.start_handler import start as start_handler

    context.user_data.clear()
    return await start_handler(update, context)


async def restart_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«Начать заново» кнопкой: сброс состояния и меню заново."""
    query = update.callback_query
    if query:
        await safe_answer(query)
    return await restart_dialog(update, context)


async def change_class(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.job_queue is not None:
        for job in context.job_queue.get_jobs_by_name(f'job_{update.effective_user.id}'):
            job.schedule_removal()
    query = update.callback_query
    await safe_answer(query)

    await safe_edit(query, "Введите новый класс")
    return GET_CLASS


# -----------------------------------------------------------
async def fallback_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Ответ на текст вне сценария: inline-меню вместо reply-клавиатуры."""
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text="Я рядом. Выберите, что сделать:",
        reply_markup=inline_menu(),
    )
    return MAIN_MENU


async def back(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)

    return await main_menu(update, context)
