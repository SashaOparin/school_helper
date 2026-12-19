import asyncio
import logging
import re

from telegram import Update, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from config.states import GPT
from db.users_crud import get_first_name
from handlers.nav import MENU, go_back, mode_exit_buttons, push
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
    push(update, context, MENU)
    context.user_data.pop("topic_title", None)

    markup = InlineKeyboardMarkup([mode_exit_buttons(context)])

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
    topic_text = ""
    if user_id and topic_title:
        try:
            topic_text = await asyncio.wait_for(
                get_topic_context(user_id, topic_title), timeout=25
            )
        except Exception as exc:  # noqa: BLE001 — контекст не должен отменять ответ модели
            logger.warning("Ассистент: контекст темы недоступен: %s", type(exc).__name__)
            topic_text = ""
    system_prompt = (
        f"Ты ассистент школьника {context.user_data.get('class_user', '')} класса. "
        + (
            f"Сейчас он разбирает тему учебника: «{context.user_data['topic_title']}». "
            if context.user_data.get("topic_title")
            else ""
        )
        + "Отвечай ТОЛЬКО по этой теме и только тем, что есть в главе. "
        "Любой вопрос не по теме главы (другой предмет, животные, бытовые советы, "
        "общие знания, «а сколько костей у человека», «как дышат кролики») — "
        "это НЕ твой вопрос: не отвечай на него по существу, не приводи фактов, "
        "не называй чисел. Вместо ответа напиши ровно одну фразу: "
        "«Этого нет в главе», затем название темы, и предложи один вопрос, "
        "который можно разобрать по этой главе. "
        "Если ответа нет в тексте главы — так и скажи, не выдумывай. "
        "Не давай готовых решений примеров и задач: помогай ученику дойти самому. "
        "Отвечай связным текстом, 3–5 предложений, до 700 символов. "
        "Не оформляй ответ нумерованным или маркированным списком, если "
        "ученик прямо не попросил список. Не обрывай мысль на полуслове. "
        "Формулы пиши только в читаемом виде Unicode (ρ = m / V, F = m · a, м/с²), "
        "без LaTeX-команд и без символов $."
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
            else "\n\nМатериала главы нет: не давай фактов вне темы, только предложи вернуться к главе."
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
        if topic_text and looks_off_topic(m_text, topic_text):
            # Вопрос не про главу: модель не зовём, фактов вне темы не будет.
            answer_text = OFF_TOPIC_TEXT.format(topic=topic_title or "эта тема")
        else:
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

    markup = InlineKeyboardMarkup([mode_exit_buttons(context)])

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


#: Короткие вежливые фразы: на них отвечаем без вызова модели.
_SMALL_TALK_RE = re.compile(
    r"^\s*(привет|здравствуй(?:те)?|добрый\s+(?:день|вечер)|спасибо|спс|благодарю|"
    r"ок(?:ей)?|понял(?:а)?|хорошо|пока)\s*[!.,)…]*\s*$",
    re.IGNORECASE,
)

#: Слова вопроса, которые не считаются признаком темы: это просьбы и служебное.
_QUESTION_STOPWORDS = {
    "объясни", "объясните", "расскажи", "расскажите", "понять", "понял", "понятно",
    "непонятно", "почему", "зачем", "какой", "какая", "какие", "каких", "сколько",
    "можно", "нужно", "помоги", "помогите", "подскажи", "этого", "такое", "такой",
    "пример", "примеры", "задач", "задача", "задачи", "реши", "решите", "давай",
    "тема", "теме", "тему", "глава", "главе", "главу", "учебник", "учебнике",
    "разбери", "объяснение", "ответ", "вопрос", "вопросы", "будет", "есть",
    "пожалуйста", "плиз", "будь", "добрый", "можешь", "сможешь", "дайте", "скажи",
    "хочу", "надо", "очень", "просто", "немного", "давай", "сейчас", "потом",
}

#: Основы служебных слов: «задачу», «задачи», «задачу» — всё это просьба.
_STOP_PREFIXES = (
    "объясн", "расскаж", "понят", "почему", "зачем", "какой", "какая", "какие",
    "скольк", "можн", "нужн", "помог", "подскаж", "пример", "зада", "задач",
    "реши", "давай", "тема", "теме", "тему", "глав", "учебник", "разбер",
    "ответ", "вопрос", "будет", "есть", "пожалуйст", "плиз", "будь", "добр",
    "можеш", "сможеш", "дайте", "скажи", "хочу", "надо", "очен", "прост",
    "немног", "сейчас", "потом",
)


def _is_service_word(word: str) -> bool:
    """Служебное слово или просьба, а не признак темы."""
    return word in _QUESTION_STOPWORDS or word.startswith(_STOP_PREFIXES)


_WORD_RE = re.compile(r"[А-Яа-яЁё]{4,}")

OFF_TOPIC_TEXT = (
    "Этого нет в главе «{topic}». Давай вернёмся к теме — спроси то, "
    "что в ней разбирается."
)


def _word_stems(text: str) -> set[str]:
    """Грубые основы слов: для сверки вопроса с текстом главы хватает."""
    return {word[:-2] for word in _WORD_RE.findall((text or "").lower())}


def looks_off_topic(question: str, chapter: str) -> bool:
    """Вопрос вообще не про главу: ни одного общего слова с её текстом.

    Сравнение по основам, а не по точным словам: «кролики» и «кролик» дают
    одну основу. Если в вопросе только служебные слова, судить не берёмся.
    """
    if not (chapter or "").strip():
        return False
    words = [
        word
        for word in _WORD_RE.findall((question or "").lower())
        if not _is_service_word(word)
    ]
    if not words:
        return False
    chapter_stems = _word_stems(chapter)
    for word in words:
        stem = word[:-2]
        if len(stem) < 3:
            continue
        if any(stem in chapter_stem for chapter_stem in chapter_stems):
            return False
    return True


def small_talk_reply(text: str) -> str | None:
    """Ответ на вежливость без модели: приветствие, благодарность, «ок»."""
    if not _SMALL_TALK_RE.match(text or ""):
        return None
    lowered = (text or "").strip().lower()
    if lowered.startswith(("спасибо", "спс", "благодарю")):
        return "Не за что. Если что-то непонятно — спрашивай."
    if lowered.startswith("пока"):
        return "До встречи! Заходи, когда будет что разобрать."
    return "Привет! Спроси по теме — разберём вместе."


#: Просьба продолжить без конкретики: главу в модель повторно не гоняем.
_FOLLOW_UP_RE = re.compile(
    r"(?i)^\s*(?:"
    r"(?:(?:расскажи|объясни|давай|а|ну)\s+)?"
    r"(?:поподробнее|подробнее|ещё|еще|дальше|продолжи|продолжай)"
    r"|(?:не\s*понял(?:а)?|непонятно|объясни\s+ещё\s+раз(?:ок)?)"
    r")\s*[!.,?…]*\s*$"
)


def follow_up_reply(text: str, topic_title: str = "") -> str | None:
    """«Расскажи подробнее» без модели: ответ по главе уже был.

    Конкретный вопрос («подробнее о давлении») сюда не попадает — он уходит
    в модель. Экономия: не платим за повторную отправку всей главы.
    """
    if not _FOLLOW_UP_RE.match(text or ""):
        return None
    if topic_title:
        return (
            f"Подробнее — в самой главе «{topic_title}»: открой её и выбери нужный "
            "пункт. Или спроси конкретно, что разобрать, — отвечу по главе."
        )
    return (
        "Подробнее — в самой главе: открой её и выбери нужный пункт. "
        "Или спроси конкретно, что разобрать, — отвечу по главе."
    )


async def ask_gpt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m_text = (update.effective_message.text or "").strip()
    if not 1 <= len(m_text) <= 2000:
        await update.effective_message.reply_text(
            "Напиши вопрос длиной от 1 до 2000 символов."
        )
        return GPT

    small_talk = small_talk_reply(m_text)
    if small_talk:
        # Экономия: на «привет» и «спасибо» модель не нужна.
        await update.effective_message.reply_text(small_talk)
        return GPT

    follow_up = follow_up_reply(m_text, context.user_data.get("topic_title") or "")
    if follow_up:
        # Экономия: «расскажи подробнее» — главу в модель повторно не шлём.
        await update.effective_message.reply_text(follow_up)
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
            try:
                await message.edit_text("Ответ не получен. Попробуй позже.")
            except Exception:  # noqa: BLE001 — последний шанс ответить новым сообщением
                try:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text="Ответ не получен. Попробуй позже.",
                        reply_markup=InlineKeyboardMarkup([mode_exit_buttons(context)]),
                    )
                except Exception:  # noqa: BLE001 — сеть недоступна
                    logger.warning("Ассистент: не удалось сообщить об ошибке", exc_info=True)
        finally:
            context.user_data.pop("gpt_busy", None)

    context.application.create_task(run_answer(), update=update)
    return GPT


# --------------------------------------------
async def back(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«Назад» ведёт в ту же тему, а не в главное меню."""
    return await go_back(update, context)
