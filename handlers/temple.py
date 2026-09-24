import asyncio
import base64
from aiosqlite import context
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes
from openai import AsyncOpenAI
from config.states import TEMPLES
from services.gpt_schedule import get_schedule_from_gpt

async def start_temple(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    keyboard = [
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
    #берём фото из сообщения
    photo = message.photo[-1]
    telegram_file = await photo.get_file()

    # скачиваем это фото к нам на комп

    image_bytes = await telegram_file.download_as_bytearray()
    image_bytes64 = base64.b64encode(image_bytes).decode('utf-8')
    image_data_url = f"data:image/jpeg;base64,{image_bytes64}"
    print(image_data_url)
    await get_schedule_from_gpt(update.effective_user.id, image_data_url)
    await message.reply_text("Расписание успешно добавлено в базу данных.")
    
    






