import asyncio
import json
import logging

import aiosqlite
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
)
from telegram.ext import (
    ContextTypes,
)

from config.states import KONTROL, GET_KONTROL_ANSWER, MAIN_MENU
from handlers.nav import MENU, go_back, mode_exit_buttons, push
from handlers.ui import escape_keeping_spoilers, safe_answer, safe_edit
from services import llm, task_cache
from services.topic_context import get_chapter_excerpt, resolve_textbook_id
from services.topic_context import get_topic_context as _cached_topic_context


CONTROL_CONTEXT_CHARS = 6000


async def get_topic_context(user_id: int, topic_title: str) -> str:
    """Материал главы для контрольной: фрагмент MD, кэш — только резерв."""
    excerpt = await get_chapter_excerpt(user_id, topic_title, limit=CONTROL_CONTEXT_CHARS)
    return excerpt or await _cached_topic_context(user_id, topic_title)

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
    push(update, context, MENU)
    context.user_data.pop("topic_title", None)

    markup = InlineKeyboardMarkup([mode_exit_buttons(context)])

    await safe_edit(
        query,
        text="Вы зашли в план подготовки к контрольной. Напиши предмет, тему и всё, что посчитаете нужным. \nПример: биология, клетки",
        reply_markup=markup,
    )
    return KONTROL


CONTROL_MAX_TOKENS = 2600
CONTROL_SYSTEM = (
    "Ты ассистент школьника {class_user} класса. Составь вопросы контрольной по теме "
    "и краткие ответы на них. Вопросов около 20, но чем меньше — тем лучше, лишь бы "
    "ученик мог получить пятёрку; не склеивай два вопроса в один. Ответ — коротко и "
    "понятно. Верни СТРОГО JSON без пояснений и без markdown:\n"
    '{{"items":[{{"q":"вопрос","a":"ответ"}}]}}'
)


def _parse_control_items(text: str) -> list[dict]:
    """Разобрать JSON модели в список вопросов и ответов; [] — формат не тот."""
    raw = str(text or "").strip()
    if not raw:
        return []
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return []
    try:
        payload = json.loads(raw[start : end + 1])
    except ValueError:
        return []
    if not isinstance(payload, dict):
        return []
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        return []
    items: list[dict] = []
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        question = str(entry.get("q") or entry.get("question") or "").strip()
        answer = str(entry.get("a") or entry.get("answer") or "").strip()
        if question:
            items.append({"q": question, "a": answer})
    return items


async def _send_control(update: Update, context: ContextTypes.DEFAULT_TYPE, items: list[dict]) -> None:
    """Показать вопросы и ответы под спойлерами одним форматом для кэша и модели."""
    chat_id = update.effective_chat.id
    markup = InlineKeyboardMarkup([mode_exit_buttons(context)])
    questions = "Вот вопросы для контрольной:\n" + "\n".join(
        f"{number}. {item['q']}" for number, item in enumerate(items, 1)
    )
    questions += "\n\nНиже ответы по которым ты можешь себя проверить."
    await context.bot.send_message(chat_id=chat_id, text=questions)

    if not any(item.get("a") for item in items):
        return
    answers = "Ответы по которым ты можешь себя проверить:\n" + "\n".join(
        f"{number}.<tg-spoiler>{item['a']}</tg-spoiler>"
        for number, item in enumerate(items, 1)
        if item.get("a")
    )
    await context.bot.send_message(
        chat_id=chat_id,
        text=escape_keeping_spoilers(answers),
        reply_markup=markup,
        parse_mode="HTML",
    )


async def hp_kontrol(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m_text = context.user_data.get("topic_title") or (
        update.effective_message.text if update.effective_message else ""
    )
    user_id = getattr(getattr(update, "effective_user", None), "id", 0)
    # Один бюджет на экран: контекст учебника и генерация вместе.
    deadline = llm_deadline(LLM_TIMEOUT_SECONDS)
    book_id = (
        await resolve_textbook_id(user_id, m_text) if user_id and m_text else None
    )

    items = None
    if book_id:
        try:
            items = await task_cache.get_task("control", book_id, m_text)
        except aiosqlite.Error:
            logger.warning("Кэш контрольных недоступен", exc_info=True)
    if items:
        # Первый ученик уже оплатил генерацию — остальным готовый набор.
        await _send_control(update, context, items)
        return GET_KONTROL_ANSWER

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
    questions_message = await context.bot.send_message(
        chat_id=update.effective_chat.id, text="Создаю вопросы для контрольной"
    )
    try:
        answer_text = await wait_for_llm(
            llm.ask(
                system=CONTROL_SYSTEM.format(
                    class_user=context.user_data.get("class_user", "")
                )
                + source_block,
                user=f"{m_text} — тема и предмет контрольной ученика.",
                max_tokens=CONTROL_MAX_TOKENS,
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

    items = _parse_control_items(answer_text)
    if not items:
        logger.warning("Контрольная: модель вернула не JSON")
        await report_llm_error(
            update,
            context,
            mode="ktrl",
            chat_id=update.effective_chat.id,
            message_id=questions_message.id,
        )
        return _error_state(update)

    await _send_control(update, context, items)
    if book_id:
        try:
            await task_cache.put_task("control", book_id, m_text, items)
        except aiosqlite.Error:
            logger.warning("Не удалось сохранить контрольную в кэш", exc_info=True)
    return GET_KONTROL_ANSWER


async def handle_text_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m_text = update.effective_message.text





# =========================================================
async def back(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«Назад» ведёт в ту же тему, а не в главное меню."""
    return await go_back(update, context)
