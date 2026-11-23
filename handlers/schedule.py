import asyncio
import base64
from aiosqlite import context
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes
from openai import AsyncOpenAI
from config.states import TEMPLES
from services.gpt_schedule import get_schedule_from_gpt
from handlers.main_menu_handlers import main_menu
from db.schedule_crud import get_schedule_items, update_subject_description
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
        text="Вы зашли в расписание дз. Отправьте своё расписание.",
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
    markup = InlineKeyboardMarkup(keyboard)
    # случай пустого расписания.
    if not schedule_lst:
        await query.edit_message_text(
            text="Расписание пока пустое.",
            reply_markup=markup,
        )
        return TEMPLES

    weekdays = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
    day_order = {day: index for index, day in enumerate(weekdays)}
    schedule_lst.sort(
        key=lambda x: (
            day_order.get(str(x["day"]).strip().lower(), len(day_order)),
            x["number_subject"] if x["number_subject"] is not None else 999,
        )
    )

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
            text += f"{day.capitalize()}:\n"

        subject_id = subject["id"]
        subject_name = subject["subject"]
        text += (
            f'{number}. <a href="https://t.me/OparinSchoolAssistant_Bot'
            f'?start=subject_{subject_id}">{subject_name}</a>\n'
        )
        number += 1

    await query.edit_message_text(
        text=f"{text}", reply_markup=markup, parse_mode="HTML"
    )
    return TEMPLES


async def update_description_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query
    if query:
        await query.answer()

    await query.edit_message_text(
        text="Нажмите на название предмета в расписании, затем отправьте новое описание."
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
