import asyncio
import logging

from telegram import InlineKeyboardMarkup

from handlers.victorina_handlers import (
    LLM_TIMEOUT_SECONDS,
    back,
    bounded_context,
    llm_deadline,
    report_llm_error,
    wait_for_llm,
)
from telegram import (
    Update,
    InlineKeyboardButton,
)
from telegram.ext import (
    ContextTypes,
)

from config.states import KONTROL, GET_KONTROL_ANSWER, MAIN_MENU
from handlers.nav import go_back
from handlers.ui import safe_answer, safe_edit
from services import llm
from services.topic_context import get_topic_context

logger = logging.getLogger(__name__)


def _error_state(update: Update):
    """После ошибки из карточки темы остаёмся в меню, иначе — в режиме."""
    return (
        MAIN_MENU
        if getattr(update, "callback_query", None) is not None
        else KONTROL
    )


async def start_kontrol(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)

    keyboard = [
        [
            InlineKeyboardButton("Назад", callback_data="back"),
            InlineKeyboardButton("В меню", callback_data="main_menu"),
        ],
    ]
    markup = InlineKeyboardMarkup(keyboard)

    await safe_edit(
        query,
        text="Вы зашли в план подготовки к контрольной. Напиши предмет, тему и всё, что посчитаете нужным. \nПример: биология, клетки",
        reply_markup=markup,
    )
    return KONTROL


async def hp_kontrol(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m_text = context.user_data.get("topic_title") or (
        update.effective_message.text if update.effective_message else ""
    )
    # Бюджет первого экрана: контекст учебника и вопросы вместе.
    deadline = llm_deadline(LLM_TIMEOUT_SECONDS)
    topic_predmet_kontrol = m_text
    user_id = getattr(getattr(update, "effective_user", None), "id", 0)
    topic_text = (
        await bounded_context(
            get_topic_context(user_id, m_text), label="Контрольная", deadline=deadline
        )
        if user_id and m_text
        else ""
    )
    source_block = (
        "\n\nМатериал из учебника (фрагмент):\n"
        + topic_text
        + "\n\nОпирайся только на этот фрагмент; если чего-то нет — "
        + "скажи, что в учебнике этого не найдено."
        if topic_text
        else ""
    )
    # Здесь уже делаешь запрос в гпт.
    questions_message = await context.bot.send_message(
        chat_id=update.effective_chat.id, text="Создаю вопросы для контрольной"
    )
    try:
        answer_text = await wait_for_llm(
            llm.ask(
                system=(
                    f"Ты ассистент школьника {context.user_data['class_user']} класса. "
                    "Cоставь достаточное количество вопросов ((старайся что бы их было как можно меньше,желательно около 20) НЕ ВТЫКАЙ 2 ВОПРОСА В 1),что бы если он знал ответы на них с высокой долей вероятности получил 5 за контрольную."
                    "В ответе дай список вопросов в формате:вопрос1;вопрос2.НЕ ВКОЕМ СЛУЧАЕ НЕ ПИШИ ПУСТЫХ ПУНКТОВ. Пиши только вопросы, ничего кроме них не пиши.В ОТВЕТЕ НЕ БОЛЬШЕ ЧЕМ 1024 СИМВОЛОВ ПИШИ."
                    + source_block
                ),
                user=f"{topic_predmet_kontrol} вот тема и предмет по которому будет контрольная ученика.",
                max_tokens=3000,
            ),
            deadline,
        )
    except (asyncio.TimeoutError, llm.LLMError) as exc:
        # В лог — только тип: текст запроса и ключ не раскрываем.
        logger.warning("Контрольная: %s", type(exc).__name__)
        await report_llm_error(
            update,
            context,
            mode="ktrl",
            chat_id=update.effective_chat.id,
            message_id=questions_message.id,
        )
        return _error_state(update)
    question_of_kontrol = answer_text.split(";")
    
  
    
    print(question_of_kontrol, "вот вопросы для контрольной")
    text = "Вот вопросы для контрольной:\n"
    for i , question in enumerate (question_of_kontrol):
        text += f"{i+1}. {question}\n"

    text += "\nНиже ответы по которым ты можешь себя проверить."
# <tg-spoiler>Скрытый</tg-spoiler>
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=text,
        # reply_markup=markup,
    )
    #-----------------
    # У второго экрана свой бюджет: вопросы уже показаны, ученик ждёт ответы.
    answers_deadline = llm_deadline(LLM_TIMEOUT_SECONDS)
    answers_message = await context.bot.send_message(
        chat_id=update.effective_chat.id, text="Создаю ответы"
    )
    try:
        answer_text = await wait_for_llm(
            llm.ask(
                system=(
                    f"Ты ассистент школьника {context.user_data['class_user']} класса. "
                    "Пиши только ответы(СТАРАЙСЯ ЧТОБЫ БЫЛО ПОНЯТНО, НО КРАТКО), ничего кроме них не пиши.Ответы пиши в формате 1. ####, новая строка 2. #### и так далее."
                    "В ОТВЕТЕ НЕ БОЛЬШЕ ЧЕМ 1024 СИМВОЛОВ ПИШИ.Пиши грамотно, без любых ошибок."
                    "Ответы должны быть оформлены в скрытом формате, например: 1.<tg-spoiler>текст ответа</tg-spoiler>."
                    + source_block
                ),
                user=f"Дай ответы на эти вопросы: {answer_text}",
                max_tokens=3200,
            ),
            answers_deadline,
        )
    except (asyncio.TimeoutError, llm.LLMError) as exc:
        # В лог — только тип: текст запроса и ключ не раскрываем.
        logger.warning("Контрольная (ответы): %s", type(exc).__name__)
        await report_llm_error(
            update,
            context,
            mode="ktrl",
            chat_id=update.effective_chat.id,
            message_id=answers_message.id,
        )
        return _error_state(update)
    question_of_kontrol = answer_text.split(";")
    keyboard = [
        [
            InlineKeyboardButton("Назад", callback_data="back"),
            InlineKeyboardButton("В меню", callback_data="main_menu"),
        ],
    ]
    markup = InlineKeyboardMarkup(keyboard)
    
    print(question_of_kontrol)
    text = "Ответы по которым ты можешь себя проверить:\n"
    for i , question in enumerate (question_of_kontrol):

        text += question

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=text,
        reply_markup=markup,
        parse_mode="HTML",
    )   
    return GET_KONTROL_ANSWER


async def handle_text_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m_text = update.effective_message.text





# =========================================================
async def back(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«Назад» ведёт в ту же тему, а не в главное меню."""
    return await go_back(update, context)
