import asyncio
import logging
import re

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from config.states import GPT
from db.users_crud import get_first_name
from handlers.nav import go_back
from handlers.ui import safe_answer, safe_edit
from handlers.victorina_handlers import (
    LLM_ERROR_TEXT,
    llm_error_markup,
    mode_retry_callback,
)
from services import llm
from services.topic_context import get_topic_context

logger = logging.getLogger(__name__)

ASSISTANT_TIMEOUT_SECONDS = 45


# Короткие просьбы по текущей теме. «Перескажи кратко» и «о чём глава» –
# пересказ; «реши»/«решение задачи»/«помоги с задачей» – ответ ассистента
# с опорой на текст главы.
TOPIC_REQUEST_PATTERN = (
    r"(?i)(перескаж|пересказ|\bкратко\b|о\s*ч[её]м\b[^\n]{0,30}?глав"
    r"|\bреши(?:те)?\b|\bрешение\b[^\n]{0,40}?\bзадач"
    r"|\bпомоги(?:те)?\s+(?:с\s+)?задач|\bпомоги(?:те)?\s+реш)"
)
_SUMMARY_RE = re.compile(r"(?i)(перескаж|пересказ|\bкратко\b|о\s*ч[её]м\b[^\n]{0,30}?глав)")
_SOLVE_RE = re.compile(
    r"(?i)(\bреши(?:те)?\b|\bрешение\b[^\n]{0,40}?\bзадач"
    r"|\bпомоги(?:те)?\s+(?:с\s+)?задач|\bпомоги(?:те)?\s+реш)"
)


def topic_request_kind(text: str) -> str | None:
    """Вернуть «summary»/«solve» для короткой просьбы или None."""
    text = (text or "").strip()
    if _SUMMARY_RE.search(text):
        return "summary"
    if _SOLVE_RE.search(text):
        return "solve"
    return None


async def handle_topic_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Маршрутизировать короткую просьбу по выбранной теме.

    Без темы те же фразы ведут в выбор темы; с темой пересказ идёт тем же
    кодом, что и кнопка «Пересказать кратко главу», а решение задачи —
    обычным ответом ассистента (``ask_gpt``) с текстом главы в промпте.
    """
    message = update.effective_message
    kind = topic_request_kind(message.text if message else "")
    topic_title = (context.user_data.get("topic_title") or "").strip()

    # Импорт внутри функции: topic_menu сам импортирует режимы.
    from handlers.topic_menu import open_topics, send_summary

    if not topic_title:
        return await open_topics(update, context)
    if kind == "summary":
        return await send_summary(update, context, {"title": topic_title})
    return await ask_gpt(update, context)



# -----------------------------------------------------------------------
async def start_gpt(update: Update, context: ContextTypes.DEFAULT_TYPE):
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
        text="Вы зашли в ассистента. Задайте вопрос.",
        reply_markup=markup,
    )
    return GPT


async def _report_assistant_error(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    retry_callback: str | None,
) -> None:
    """Заменить «Ушёл за ответом» на понятную ошибку с кнопками."""
    markup = llm_error_markup(retry_callback or "gpt_ask")
    try:
        await context.bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=LLM_ERROR_TEXT,
            reply_markup=markup,
        )
    except Exception:  # noqa: BLE001 — сообщение могло уже исчезнуть
        await context.bot.send_message(
            chat_id=chat_id, text=LLM_ERROR_TEXT, reply_markup=markup
        )


async def generate_and_send_answer(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    m_text: str,
    user_id: int | None = None,
    retry_callback: str | None = None,
):
    message_history = context.user_data.get("message_history", [])

    first_name = context.user_data.get("first_name") or ""
    if not first_name and user_id:
        first_name = await get_first_name(user_id)
        if first_name:
            context.user_data["first_name"] = first_name

    # чистим историю
    if len(message_history) >= 6:
        message_history.pop(0)
        message_history.pop(0)

    # Транспорт — services.llm (Kimi): промпт и история диалога те же.
    topic_title = context.user_data.get("topic_title") or ""
    topic_text = (
        await get_topic_context(user_id, topic_title)
        if user_id and topic_title
        else ""
    )
    system_prompt = (
        f"Ты ассистент школьника {context.user_data.get('class_user', '')} класса, "
        + (
            f"сейчас разбирается тема из учебника: «{context.user_data['topic_title']}». "
            if context.user_data.get("topic_title")
            else ""
        )
        +
        "ты должен не давать точный ответ, а давать то, после чего "
        "школьник подумал и сам всё сделал.Если вопрос не требует от "
        "тебя решения к примеру задачи или написания сочинения и так "
        "дале, то можно ответить прямо и понятно,к примеру (cколько "
        "костей у человека),(что делать если ты потерялся в лесу) и т.д.."
        "Отвечай КРАТКО: не более 5 пунктов и 700 символов. Каждый пункт — законченная мысль. Запрещено оставлять пустые номера (пункт без текста) и обрывать последний пункт на полуслове."
        + (
            f" Обращайся к ученику по имени: {first_name}"
            " (не чаще одного раза в ответе)."
            if first_name
            else ""
        )
        + (
            "\n\nМатериал из учебника (фрагмент):\n"
            + topic_text
            + "\n\nОпирайся только на этот фрагмент; если чего-то нет — "
            + "скажи, что в учебнике этого не найдено."
            if topic_text
            else ""
        )
    )
    user_prompt = m_text
    history_lines = [
        f"{'Ученик' if item.get('role') == 'user' else 'Ассистент'}: "
        f"{item.get('content', '')}"
        for item in message_history
        if isinstance(item, dict) and item.get("content")
    ]
    if history_lines:
        user_prompt = (
            "История диалога:\n"
            + "\n".join(history_lines)
            + f"\n\nНовый вопрос ученика: {m_text}"
        )

    try:
        answer_text = (
            await asyncio.wait_for(
                llm.ask(system_prompt, user_prompt, max_tokens=2500),
                timeout=ASSISTANT_TIMEOUT_SECONDS,
            )
        ).strip() or "Ответ не получен."
    except (asyncio.TimeoutError, llm.LLMError) as exc:
        # В лог — только тип: текст запроса и ключ не раскрываем.
        logger.warning("Ассистент: %s", type(exc).__name__)
        await _report_assistant_error(context, chat_id, message_id, retry_callback)
        return
    # Убираем висячие пустые пункты вида "6." в конце ответа.
    answer_text = re.sub(r"(?:\n+\d+[.)]\s*)+$", "", answer_text).strip() or "Ответ не получен."
    message_history.append({"role": "user", "content": m_text})
    message_history.append({"role": "assistant", "content": answer_text})
    context.user_data["message_history"] = message_history

    keyboard = [
        [
            InlineKeyboardButton("Назад", callback_data="back"),
            InlineKeyboardButton("В меню", callback_data="main_menu"),
        ]
    ]
    markup = InlineKeyboardMarkup(keyboard)

    # Длинный ответ режем по абзацам, а не обрезаем на полуслове.
    limit = 3500
    parts, buf = [], ""
    for block in answer_text.split("\n\n"):
        if len(buf) + len(block) + 2 > limit and buf:
            parts.append(buf)
            buf = block
        else:
            buf = (buf + "\n\n" + block) if buf else block
    if buf:
        parts.append(buf)

    await context.bot.edit_message_text(
        chat_id=chat_id,
        message_id=message_id,
        text=parts[0],
        reply_markup=markup,
    )
    for extra in parts[1:]:
        await context.bot.send_message(chat_id=chat_id, text=extra, reply_markup=markup)


async def ask_gpt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m_text = (update.effective_message.text or "").strip()
    if not 1 <= len(m_text) <= 2000:
        await update.effective_message.reply_text(
            "Напиши вопрос длиной от 1 до 2000 символов."
        )
        return GPT

    if context.user_data.get("gpt_busy"):
        await update.effective_message.reply_text("Дождись предыдущего ответа.")
        return GPT

    chat_id = update.effective_chat.id
    message = await context.bot.send_message(
        chat_id=chat_id, text="Ушёл за ответом, скоро вернусь"
    )
    context.user_data["gpt_busy"] = True
    retry_callback = mode_retry_callback(update, context, "ask")

    async def run_answer():
        try:
            await asyncio.wait_for(
                generate_and_send_answer(
                    context,
                    chat_id,
                    message.id,
                    m_text,
                    user_id=update.effective_user.id,
                    retry_callback=retry_callback,
                ),
                timeout=45,
            )
        except Exception:
            await message.edit_text("Ответ не получен. Попробуй позже.")
        finally:
            context.user_data.pop("gpt_busy", None)

    context.application.create_task(run_answer(), update=update)
    return GPT


# --------------------------------------------
async def back(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«Назад» ведёт в ту же тему, а не в главное меню."""
    return await go_back(update, context)
