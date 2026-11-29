from telegram import (
    Update,
    ReplyKeyboardMarkup,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    ContextTypes,
)
from config.states import GET_CLASS, MAIN_MENU, SETTINGS, KONTROL

# from ..config.states import GET_CLASS, MAIN_MENU, SETTINGS
from db.users_crud import update_user
from handlers.job_reminder import reminder
from datetime import time
from zoneinfo import  ZoneInfo
from db.schedule_crud import get_schedule_items


# --------------------------------------------------------
async def get_users_class(update: Update, context: ContextTypes.DEFAULT_TYPE):
    class_user = update.effective_message.text
    if class_user.isdigit() and int(class_user) <= 11:
        await update_user(update.effective_user.id, int(class_user))
        context.user_data["class_user"] = int(class_user)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"Информация о тебе: {update.effective_user.full_name} {class_user} класс",
        )
        return await main_menu(update, context)
    else:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Неверный формат класса. Напиши только номер класса без букв или нет такого класса.",
        )
        return GET_CLASS


# ----------------------------------------------------------------------------------------


async def main_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Asia/Novosibirsk
    context.job_queue.run_daily(
            reminder,
            time(16, 0, tzinfo=ZoneInfo('Europe/Moscow')),
            data={"name": update.effective_user.username},
            name=f"job_{update.effective_user.id}",
            user_id=update.effective_user.id,
        )
    schedule_items = await get_schedule_items(update.effective_user.id)
    keyboard = [
        [InlineKeyboardButton("Поменять класс", callback_data="settings")],
        [InlineKeyboardButton("Спросить у Ассистента", callback_data="gpt_ask", style="primary")],
        [InlineKeyboardButton("Викторина", callback_data="victor",style="primary")],
        [InlineKeyboardButton("Подготовиться к контрольной", callback_data="kontrol",style="primary")]]
    if schedule_items:
        keyboard += [[InlineKeyboardButton("Моё расписание", callback_data="open_schedule",style="success")]]
    else:
        keyboard += [[InlineKeyboardButton("Добавить расписание", callback_data="start_schedule",style="success")]]

    
    markup = InlineKeyboardMarkup(keyboard)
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
        await query.edit_message_text(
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
    
    query = update.callback_query
    await query.answer("Вы зашли в смену класса")#, show_alert=True)

    keyboard = [
        [InlineKeyboardButton("Поменять класс", callback_data="change_class")],
        [InlineKeyboardButton("Назад", callback_data="back")],
    ]
    markup = InlineKeyboardMarkup(keyboard)
    class_user = update.effective_message.text 
    await query.edit_message_text(
        text=f"Ваш класс: {class_user}",
        reply_markup=markup,
    )
    return SETTINGS


# -----------------------------------------------------------------------------------
async def change_class(update: Update, context: ContextTypes.DEFAULT_TYPE):
    for job in context.job_queue.get_jobs_by_name(f'job_{update.effective_user.id}'):
            job.schedule_removal()
    query = update.callback_query
    await query.answer()

    await query.edit_message_text("Введите новый класс")
    return GET_CLASS


# -----------------------------------------------------------
async def back(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    return await main_menu(update, context)
