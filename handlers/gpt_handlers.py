import asyncio
from aiosqlite import context
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes
from openai import AsyncOpenAI

from config.states import GPT
from handlers.main_menu_handlers import main_menu


# Активные запросы пользователей.
active_gpt_tasks = {}


# -----------------------------------------------------------------------
async def start_gpt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    keyboard = [
        [InlineKeyboardButton("Назад", callback_data="back")],
    ]
    markup = InlineKeyboardMarkup(keyboard)

    await query.edit_message_text(
        text="Вы зашли в ассистента. Задайте вопрос.",
        reply_markup=markup,
    )
    return GPT


async def generate_and_send_answer(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    user_id: int,
    message_id: int,
    m_text: str,
):
    task_key = (chat_id, user_id)
    message_history = context.user_data.get("message_history", [])

    # чистим историю
    if len(message_history) >= 6:
        message_history.pop(0)
        message_history.pop(0)

    # ===========================
    client = AsyncOpenAI()
    # ===========================
    response = await client.responses.create(
        model="gpt-5-mini",
        input=[
            {
                "role": "developer",
                "content": (
                    f"Ты ассистент школьника {context.user_data['class_user']} класса, "
                    "ты должен не давать точный ответ, а давать то, после чего "
                    "школьник подумал и сам всё сделал.Если вопрос не требует от "
                    "тебя решения к примеру задачи или написания сочинения и так "
                    "дале, то можно ответить прямо и понятно,к примеру (cколько "
                    "костей у человека),(что делать если ты потерялся в лесу) и т.д.."
                    "В ОТВЕТЕ НЕ БОЛЬШЕ ЧЕМ 1024 СИМВОЛОВ ПИШИ."
                ),
            },
        ]
        + message_history
        + [{"role": "user", "content": m_text}],
        tools=[{"type": "web_search"}],
    )
    answer_text = response.output_text
    message_history.append({"role": "user", "content": m_text})
    message_history.append({"role": "assistant", "content": answer_text})
    context.user_data["message_history"] = message_history

    keyboard = [[InlineKeyboardButton("Назад", callback_data="back")]]
    markup = InlineKeyboardMarkup(keyboard)

    warning_message_id = context.user_data.pop("gpt_warning_message_id", None)
    second_question = context.user_data.pop("gpt_second_question", False)
    if warning_message_id:
        try:
            await context.bot.delete_message(
                chat_id=chat_id,
                message_id=warning_message_id,
            )
        except Exception:
            pass
    if second_question:
        answer_text = f"Ответ на вопрос:\n«{m_text}»\n\n{answer_text}"

    await context.bot.edit_message_text(
        chat_id=chat_id,
        message_id=message_id,
        text=answer_text,
        reply_markup=markup,
    )
    active_gpt_tasks.pop(task_key, None)


async def ask_gpt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m_text = update.effective_message.text
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    task_key = (chat_id, user_id)
    active_task = active_gpt_tasks.get(task_key)

    if active_task and not active_task.done():
        warning_message_id = context.user_data.get("gpt_warning_message_id")
        if not warning_message_id:
            warning = await context.bot.send_message(
                chat_id=chat_id,
                text="Одновременно можно отправить только один запрос.",
            )
            context.user_data["gpt_warning_message_id"] = warning.id
            context.user_data["gpt_second_question"] = True
        return GPT

    message = await context.bot.send_message(
        chat_id=chat_id, text="Ушёл за ответом, скоро вернусь"
    )
    # запускаем GPT в фоне
    task = asyncio.create_task(
        generate_and_send_answer(
            context=context,
            chat_id=chat_id,
            user_id=user_id,
            message_id=message.id,
            m_text=m_text,
        )
    )
    active_gpt_tasks[task_key] = task
    return GPT


# --------------------------------------------
async def back(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    context.user_data["preserve_callback_message"] = True
    return await main_menu(update, context)
