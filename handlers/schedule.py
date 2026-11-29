import asyncio
import base64
import html
from aiosqlite import context
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes
from openai import AsyncOpenAI
from config.states import TEMPLES
from services.gpt_schedule import get_schedule_from_gpt
from handlers.main_menu_handlers import main_menu
from db.schedule_crud import (
    delete_schedule_item,
    delete_schedule_items,
    get_schedule_item_by_id,
    get_schedule_items,
    update_subject_description,
)
from config.states import EDITING_DESC


async def schedule_added(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    await update.effective_message.reply_text(
        "Расписание успешно добавлено в базу данных."
    )
    return await main_menu(update, context)


async def start_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    return await _show_schedule_upload(query)


async def _show_schedule_upload(
    query, text="Вы зашли в расписание дз. Отправляйте расписание по одному фото за раз."
):
    keyboard = [
        [InlineKeyboardButton("Завершить", callback_data="schedule_added")],
        [InlineKeyboardButton("Назад", callback_data="back")],
    ]
    markup = InlineKeyboardMarkup(keyboard)
    # keyboard = [
    #     [InlineKeyboardButton("Отправить расписание", callback_data="temple_foto")],
    # ]
    # markup = InlineKeyboardMarkup(keyboard)

    await query.edit_message_text(
        text=text,
        reply_markup=markup,
    )
    return TEMPLES


# async def temple_drop_foto(update: Update, context: ContextTypes.DEFAULT_TYPE):


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    photo = message.photo[-1]
    telegram_file = await photo.get_file()
    image_bytes = await telegram_file.download_as_bytearray()
    image_bytes64 = base64.b64encode(image_bytes).decode("utf-8")
    image_data_url = f"data:image/jpeg;base64,{image_bytes64}"

    await get_schedule_from_gpt(update.effective_user.id, image_data_url)
    return await schedule_added(update, context)


async def open_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query:
        await query.answer()

    schedule_lst = await get_schedule_items(update.effective_user.id)
    keyboard = [
        [InlineKeyboardButton("В главное меню", callback_data="main_menu")],
        [InlineKeyboardButton("Создать описание", callback_data="update_description")],
    ]
    # случай пустого расписания.
    if not schedule_lst:
        markup = InlineKeyboardMarkup(keyboard)
        await query.edit_message_text(
            text="Расписание пока пустое.",
            reply_markup=markup,
        )
        return TEMPLES

    keyboard.append(
        [
            InlineKeyboardButton(
                "Удалить всё расписание",
                callback_data="request_schedule_deletion",
            )
        ]
    )
    markup = InlineKeyboardMarkup(keyboard)

    weekdays = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
    day_order = {day: index for index, day in enumerate(weekdays)}

    def schedule_sort_key(schedule_item):
        day = str(schedule_item["day"]).strip().lower()
        if day in day_order:
            day_position = day_order[day]
        else:
            day_position = len(day_order)

        subject_number = schedule_item["number_subject"]
        if subject_number is None:
            subject_number = 999

        return day_position, subject_number

    schedule_lst.sort(key=schedule_sort_key)

    text = ""
    current_day = None
    number = 1
    for subject in schedule_lst:
        day = str(subject["day"]).strip().lower()
        if day != current_day:
            current_day = day
            number = 1
            if text:
                text += "\n"
            text += f"{html.escape(day.capitalize())}:\n"

        subject_id = subject["id"]
        subject_name = str(subject["subject"])
        text += (
            f'{number}. <a href="https://t.me/OparinSchoolAssistant_Bot'
            f'?start=subject_{subject_id}">{html.escape(subject_name)}</a>\n'
        )
        number += 1

    await query.edit_message_text(
        text=text, reply_markup=markup, parse_mode="HTML"
    )
    return TEMPLES


async def request_schedule_deletion(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await query.answer()
    keyboard = [
        [
            InlineKeyboardButton(
                "Да, удалить всё", callback_data="confirm_schedule_deletion"
            )
        ],
        [InlineKeyboardButton("Отмена", callback_data="cancel_schedule_deletion")],
    ]
    await query.edit_message_text(
        text=(
            "Вы уверены, что хотите удалить всё своё расписание? "
            "Это действие нельзя отменить."
        ),
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return TEMPLES


async def confirm_schedule_deletion(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    await delete_schedule_items(update.effective_user.id)
    await query.answer("Расписание удалено.")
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
    await query.answer()

    subject_id = context.user_data.get("editing_id")
    if subject_id is None:
        await query.edit_message_text("Сначала выберите предмет из расписания.")
        return EDITING_DESC

    subject = await get_schedule_item_by_id(update.effective_user.id, subject_id)
    if subject is None:
        context.user_data.pop("editing_id", None)
        context.user_data.pop("editing_prompt_id", None)
        await query.edit_message_text("Этот предмет уже отсутствует в расписании.")
        return TEMPLES

    keyboard = [
        [
            InlineKeyboardButton(
                "Да, удалить предмет",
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
    await query.edit_message_text(
        text=(
            f"Удалить предмет «{subject['subject']}»? "
            "Остальные предметы этого дня будут перенумерованы."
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
        await query.answer(
            "Сначала выберите предмет из расписания.",
            show_alert=True,
        )
        return EDITING_DESC

    deleted = await delete_schedule_item(update.effective_user.id, subject_id)
    context.user_data.pop("editing_id", None)
    context.user_data.pop("editing_prompt_id", None)

    if not deleted:
        await query.answer(
            "Этот предмет уже отсутствует в расписании.",
            show_alert=True,
        )
        await query.edit_message_text("Этот предмет уже отсутствует в расписании.")
        return TEMPLES

    return await open_schedule(update, context)


async def cancel_subject_deletion(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    return await open_schedule(update, context)


async def update_description_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    if query:
        await query.answer()

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=(
            "Нажмите на название предмета в расписании, "
            "затем отправьте новое описание."
        ),
    )
    return TEMPLES


async def save_subject_description(update: Update, context: ContextTypes.DEFAULT_TYPE):
    subject_id = context.user_data.get("editing_id")
    if subject_id is None:
        await update.effective_message.reply_text("Сначала выберите предмет в расписании.")
        return EDITING_DESC

    description = update.effective_message.text.strip()
    if not description:
        await update.effective_message.reply_text("Описание не может быть пустым.")
        return EDITING_DESC

    await update_subject_description(subject_id, description)
    await update.effective_message.reply_text("Описание предмета сохранено.")
    context.user_data.pop("editing_id", None)
    context.user_data.pop("editing_prompt_id", None)
    return await main_menu(update, context)


async def ya_angl(update: Update, context: ContextTypes.DEFAULT_TYPE, subj):
    await context.bot.send_message(
        chat_id=update.effective_user.id, text="Я английский" + subj
    )
