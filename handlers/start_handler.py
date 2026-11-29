import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from config.states import EDITING_DESC, GET_CLASS
from db.schedule_crud import get_schedule_item_by_id
from db.users_crud import create_user, get_user
from handlers.main_menu_handlers import main_menu

logger = logging.getLogger(__name__)


def _parse_subject_id(args):
    if not args:
        return None

    prefix, separator, value = args[0].partition("_")
    if prefix != "subject" or not separator or not value.isascii() or not value.isdigit():
        return None

    try:
        subject_id = int(value)
    except ValueError:
        return None

    if not 0 < subject_id <= 9_223_372_036_854_775_807:
        return None
    return subject_id


async def _delete_message_if_possible(bot, chat_id, message_id):
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except TelegramError:
        logger.warning(
            "Could not delete message %s in chat %s",
            message_id,
            chat_id,
            exc_info=True,
        )


async def _clear_editing_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    prompt_id = context.user_data.pop("editing_prompt_id", None)
    context.user_data.pop("editing_id", None)
    if prompt_id is not None:
        await _delete_message_if_possible(
            context.bot,
            update.effective_user.id,
            prompt_id,
        )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message is not None:
        await _delete_message_if_possible(
            context.bot,
            update.effective_chat.id,
            update.message.message_id,
        )

    is_subject_link = bool(
        context.args and context.args[0].startswith("subject_")
    )
    if is_subject_link:
        subject_id = _parse_subject_id(context.args)
        if subject_id is None:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="Ссылка на предмет повреждена или устарела.",
            )
        else:
            subject = await get_schedule_item_by_id(
                update.effective_user.id,
                subject_id,
            )
            if subject is not None:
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
                context.user_data["editing_id"] = subject_id
                context.user_data["editing_prompt_id"] = prompt_message.message_id
                return EDITING_DESC

            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="Этот предмет больше не найден в расписании.",
            )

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

    class_user = context.user_data.get("class_user") or user["class"]
    if class_user is None:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Кажется, мы не знаем, в каком ты классе. Пожалуйста, укажи его.",
        )
        return GET_CLASS

    context.user_data["class_user"] = class_user
    return await main_menu(update, context)
