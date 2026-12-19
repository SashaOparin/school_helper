from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.error import TelegramError
from telegram.ext import (
    ContextTypes,
)
import asyncio
import logging
import random
import time

from config.states import GET_VICTOR_TOPIC, GET_VICTOR_ANSWER, MAIN_MENU
import json
from db.victorina_crud import create_victorina, get_victorina
from db.users_crud import get_first_name
from handlers.nav import MENU, MODE, NAV_KEY, go_back, mode_exit_buttons, push
from handlers.ui import safe_answer, safe_edit
from services import llm
from services.topic_context import get_chapter_excerpt
from services.topic_context import get_topic_context as _cached_topic_context


QUIZ_CONTEXT_CHARS = 6000


async def get_topic_context(user_id: int, topic_title: str) -> str:
    """Материал главы: дешёвый фрагмент из MD, кэш — только резерв.

    Викторине нужны факты, а не вся глава: 6 тыс. символов хватает, и это
    втрое дешевле полного текста. Прежняя функция для глав длиннее 20 тыс.
    ещё и звала модель сделать конспект по частям.
    """
    excerpt = await get_chapter_excerpt(user_id, topic_title, limit=QUIZ_CONTEXT_CHARS)
    return excerpt or await _cached_topic_context(user_id, topic_title)

logger = logging.getLogger(__name__)

LLM_TIMEOUT_SECONDS = 90
QUIZ_START_COOLDOWN_SECONDS = 30.0
# Фрагмент учебника — необязательное обогащение. Конспект длинной главы сам
# ходит в модель (services.topic_context), поэтому у него отдельная доля
# бюджета: иначе экран ждал бы контекст дольше самой викторины.
CONTEXT_TIMEOUT_SECONDS = 30
LLM_ERROR_TEXT = "Модель не ответила. Попробуй ещё раз через минуту."
_MODE_FALLBACKS = {
    "quiz": "victor",
    "ktrl": "kontrol",
    "ask": "gpt_ask",
    "sum": "topic_start",
}


def llm_deadline(timeout: float) -> float:
    """Момент, к которому экран обязан ответить ученику.

    Один бюджет на все обращения к модели внутри экрана: контекст учебника и
    генерация не могут вместе тянуть дольше ``timeout`` секунд.
    """
    return asyncio.get_running_loop().time() + timeout


def remaining(deadline: float) -> float:
    """Сколько ещё можно ждать модель; не меньше одного тика таймера."""
    return max(0.05, deadline - asyncio.get_running_loop().time())


async def wait_for_llm(coro, deadline: float):
    """Дождаться модели в пределах бюджета экрана, иначе TimeoutError."""
    return await asyncio.wait_for(coro, timeout=remaining(deadline))


async def bounded_context(
    coro, *, label: str, deadline: float | None = None
) -> str:
    """Дождаться фрагмента учебника, не роняя экран из-за модели.

    ``services.topic_context`` сам вызывает ``llm.ask`` без тайм-аута, поэтому
    ждать его без ограничения нельзя: зависший конспект держал бы
    «Придумываю викторину» бесконечно. Тайм-аут и ошибка модели означают лишь
    «контекста нет» — режим продолжает работу без фрагмента.
    """
    timeout = CONTEXT_TIMEOUT_SECONDS
    if deadline is not None:
        timeout = min(timeout, remaining(deadline))
    try:
        return await asyncio.wait_for(coro, timeout=timeout)
    except (asyncio.TimeoutError, llm.LLMError, OSError) as exc:
        logger.warning("%s: контекст учебника — %s", label, type(exc).__name__)
        return ""


def mode_retry_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, mode: str) -> str:
    """Callback, который перезапустит текущий режим по той же теме."""
    data = getattr(getattr(update, "callback_query", None), "data", None)
    if isinstance(data, str) and data.startswith(f"mode:{mode}:"):
        return data

    stack = context.user_data.get(NAV_KEY)
    if isinstance(stack, list):
        for entry in reversed(stack):
            if not isinstance(entry, dict):
                continue
            if entry.get("screen") == MODE and entry.get("mode") == mode:
                index = entry.get("topic_index")
                if isinstance(index, int):
                    return f"mode:{mode}:{index}"

    title = context.user_data.get("topic_title")
    topics = context.user_data.get("topic_list")
    if title and isinstance(topics, list):
        for index, topic in enumerate(topics):
            if isinstance(topic, dict) and topic.get("title") == title:
                return f"mode:{mode}:{index}"
    return _MODE_FALLBACKS.get(mode, "main_menu")


def llm_error_markup(callback: str) -> InlineKeyboardMarkup:
    """Кнопки после ошибки модели: повторить тот же режим или выйти в меню."""
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Повторить", callback_data=callback)],
            [InlineKeyboardButton("В меню", callback_data="main_menu")],
        ]
    )


async def _drop_placeholder(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int | None
) -> None:
    """Убрать служебное сообщение режима; сбой удаления не роняет экран."""
    if message_id is None:
        return
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception as error:  # noqa: BLE001 — сообщение могло уже исчезнуть
        logger.debug("Служебное сообщение уже удалено: %s", type(error).__name__)


async def report_llm_error(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    mode: str,
    chat_id: int,
    message_id: int | None = None,
) -> None:
    """Убрать служебное сообщение режима и показать ошибку с кнопками.

    Отправка тоже best-effort: если сеть легла, обработчик не должен падать
    поверх уже показанной ученику ошибки.
    """
    await _drop_placeholder(context, chat_id, message_id)
    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text=LLM_ERROR_TEXT,
            reply_markup=llm_error_markup(mode_retry_callback(update, context, mode)),
        )
    except TelegramError as error:
        logger.warning("Ответ про ошибку модели не доставлен: %s", type(error).__name__)


# ---------------------------------------------------------------------------
async def victor_topic(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await safe_answer(query)
    push(update, context, MENU)
    context.user_data.pop("topic_title", None)

    markup = InlineKeyboardMarkup([mode_exit_buttons(context)])

    await safe_edit(
        query,
        text="Введите название темы для викторины",
        reply_markup=markup,
    )

    return GET_VICTOR_TOPIC


async def victor_asver(update: Update, context: ContextTypes.DEFAULT_TYPE):
    now = time.monotonic()
    last_start = context.user_data.get("quiz_last_started_at")
    if last_start is not None and now - last_start < QUIZ_START_COOLDOWN_SECONDS:
        logger.info(
            "Викторина: повторный старт через %.2f с пропущен как дубль", now - last_start
        )
        if context.user_data.get("question_list") and context.user_data.get("num_quest", 0) < len(context.user_data["question_list"]):
            return GET_VICTOR_ANSWER
        return None
    context.user_data["quiz_last_started_at"] = now

    tema = context.user_data.get("topic_title") or (
        update.effective_message.text if update.effective_message else ""
    )
    if not tema:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="Сначала выберите тему из учебника.",
        )
        return GET_VICTOR_TOPIC
    class_user = context.user_data.get("class_user")
    message = await context.bot.send_message(
            chat_id=update.effective_chat.id, text="Придумываю викторину 😉"
        )
    #пытаемся взять викторину из БД
    question_list = await get_victorina(class_num=class_user, topic=tema)
    logger.debug("Викторина: получено вопросов из БД: %s", len(question_list or []))

    # готовим викторину к задаванию вопросов
    if 'last_quest_id' in context.user_data:
        context.user_data.pop('last_quest_id')
    context.user_data['win'] = 0
    context.user_data['wrong_answers'] = []

    cache_miss = not question_list

    answer_text = ""
    if cache_miss:
        # Один бюджет на экран: и контекст учебника, и генерация вопросов.
        deadline = llm_deadline(LLM_TIMEOUT_SECONDS)
        user_id = getattr(getattr(update, "effective_user", None), "id", 0)
        topic_text = (
            await bounded_context(
                get_topic_context(user_id, tema), label="Викторина", deadline=deadline
            )
            if user_id
            else ""
        )
        try:
            answer_text = await wait_for_llm(
                llm.ask(
                    system=(
                        f"Сделай викторину за {class_user} класс на тему, которую скажет "
                        "пользователь. В викторине должно быть пять вопросов.Ответы должны "
                        "быть не более 32 символов. Формат ответа должен быть следующий:"
                        + '{"victorina":[{"question":"...", "answers":["...","...","...","..."], "correct_answer":".."}]}'
                        + "\nНИЧЕГО КРОМЕ ЭТОГО НЕ ПИШИ"
                        + (
                            "\n\nМатериал из учебника (фрагмент):\n"
                            + topic_text
                            + "\n\nОпирайся только на этот фрагмент; если чего-то нет — "
                            + "скажи, что в учебнике этого не найдено."
                            if topic_text
                            else ""
                        )
                    ),
                    user=tema,
                    max_tokens=1200,
                ),
                deadline,
            )
        except (asyncio.TimeoutError, llm.LLMError) as exc:
            # В лог — только тип: текст запроса и ключ не раскрываем.
            logger.warning("Викторина: %s", type(exc).__name__)
            await report_llm_error(
                update,
                context,
                mode="quiz",
                chat_id=update.effective_chat.id,
                message_id=message.id,
            )
            return (
                MAIN_MENU
                if getattr(update, "callback_query", None) is not None
                else GET_VICTOR_TOPIC
            )

    # проверяем структуру до записи в БД и до показа вопросов
    try:
        questions = question_list or json.loads(answer_text)["victorina"]
        valid = isinstance(questions, list) and len(questions) == 5
        for q in questions if valid else []:
            a = q.get("answers") if isinstance(q, dict) else None
            valid = valid and isinstance(q.get("question"), str) and 1 <= len(q["question"]) <= 1500
            valid = valid and isinstance(a, list) and len(a) == 4
            valid = valid and all(isinstance(s, str) and 1 <= len(s) <= 32 for s in (a or []))
            valid = valid and len(set(a)) == 4 and q.get("correct_answer") in a
        if not valid:
            raise ValueError("Invalid quiz")
        question_list = questions
    except (ValueError, KeyError, TypeError, AttributeError):
        # Служебное сообщение не должно остаться висеть над ошибкой.
        await _drop_placeholder(context, update.effective_chat.id, message.id)
        await update.effective_message.reply_text("Некорректная викторина. Выбери другую тему.")
        return GET_VICTOR_TOPIC

    if cache_miss:
        await create_victorina(class_num=class_user, topic=tema, question_list=question_list)
    
    # одинаковые действия для БД и ГПТ
    for question in question_list:
        random.shuffle(question["answers"])

    context.user_data["question_list"] = question_list
    context.user_data["num_quest"] = 0
    await _drop_placeholder(context, update.effective_chat.id, message.id)
    return await ask_question(update, context)


# -------------------------------------------------------------------------------
async def ask_question(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    
    question_list = context.user_data["question_list"]
    question = question_list[context.user_data["num_quest"]]
    keyboard = []
    
    for i, answer in enumerate(question["answers"]):
        payload = f"v:{context.user_data['num_quest']}:{i}."
        row = [InlineKeyboardButton(answer, callback_data=payload)]

        keyboard.append(row)
    markup = InlineKeyboardMarkup(keyboard)
    
    message = await context.bot.send_message(
        chat_id=update.effective_chat.id, text=question["question"], reply_markup=markup
    )
    active_id = getattr(message, "message_id", None) or getattr(message, "id", None)
    if active_id is not None:
        context.user_data["quiz_active_message_id"] = active_id

    return GET_VICTOR_ANSWER

async def get_ansver(update: Update, context: ContextTypes.DEFAULT_TYPE):

    query = update.callback_query
    await safe_answer(query)

    # разбираем payload до любых изменений состояния и удаления прошлого сообщения
    try:
        prefix, n, i = query.data.removesuffix(".").split(":")
        questions = context.user_data["question_list"]
        if prefix != "v" or int(n) != context.user_data["num_quest"]:
            return GET_VICTOR_ANSWER
        if not 0 <= int(i) < len(questions[int(n)]["answers"]):
            return GET_VICTOR_ANSWER
        selected = questions[int(n)]["answers"][int(i)]
    except (ValueError, KeyError, IndexError, AttributeError, TypeError):
        return GET_VICTOR_ANSWER

    active_mid = context.user_data.get("quiz_active_message_id")
    message_obj = getattr(query, "message", None)
    msg_id = getattr(message_obj, "message_id", None) or getattr(message_obj, "id", None)
    if active_mid is not None and msg_id is not None and msg_id != active_mid:
        logger.info("Викторина: нажатие на устаревшее сообщение вопроса проигнорировано")
        return GET_VICTOR_ANSWER

    context.user_data['win'] = context.user_data.get('win', 0)  
    context.user_data['wrong_answers'] = context.user_data.get('wrong_answers', [])


    last_quest_id = context.user_data.get('last_quest_id')
    if last_quest_id: 
        # Сбой удаления прошлого вопроса не должен ронять ответ ученика.
        await _drop_placeholder(context, update.effective_chat.id, last_quest_id)

    question_list = context.user_data["question_list"] 
    current_question = questions[int(n)]

    user_answer = selected
    correct_answer = current_question["correct_answer"]
    
    if user_answer == correct_answer:
        await safe_edit(
            query,
            f"Вопрос: {current_question['question']}\n\n"
            f"Правильный ответ: {correct_answer}\n"
            "Это ваш ответ ✅"
        )
        context.user_data['win'] += 1
    else:
        await safe_edit(
            query,
            f"Вопрос: {current_question['question']}\n\n"
            f"Ваш ответ: {user_answer}❌\n"
            f"Правильный ответ: {correct_answer}"
        )
        context.user_data['wrong_answers'].append({
            "question": current_question["question"],
            "user_answer": user_answer,
            "correct_answer": correct_answer,
        })
        
     
    context.user_data["num_quest"] += 1
    context.user_data['last_quest_id'] = query.message.id
    if context.user_data["num_quest"] < len(question_list):
        return await ask_question(update, context)
    else:
        if context.user_data['win'] / len(question_list) < 3 / 5:
            grade = 2
        else:
            grade = context.user_data['win'] * 5 / len(question_list)

        first_name = context.user_data.get("first_name") or ""
        if not first_name:
            user = getattr(update, "effective_user", None)
            if user is not None:
                first_name = await get_first_name(user.id)
                if first_name:
                    context.user_data["first_name"] = first_name
        total = len(question_list)
        if first_name:
            result_text = (
                f"{first_name}, {context.user_data['win']} из {total} — "
                f"твоя оценка: {grade}"
            )
        else:
            result_text = (
                f"Правильных ответов: {context.user_data['win']} из {total}. "
                f"Твоя оценка: {grade}"
            )

        wrong_answers = context.user_data['wrong_answers']
        if wrong_answers:
            result_text += "\n\nВаши неправильные ответы:"
            for wrong in wrong_answers:
                result_text += (
                    f"\n\nВопрос: {wrong['question']}\n"
                    f"Ваш ответ: {wrong['user_answer']} ❌\n"
                    f"Правильный ответ: {wrong['correct_answer']}"
                )
        if len(result_text) > 4000:
            result_text = result_text[:3990].rstrip() + "…"

        await safe_edit(
            query,
            text=result_text,
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "Ещё раз по этой теме", callback_data="victor_again"
                        )
                    ],
                    mode_exit_buttons(context),
                ]
            ),
        )

        # Итог остаётся на экране: дальше «Ещё раз» или «Назад» в тему.
        return GET_VICTOR_ANSWER


async def victor_again(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Пройти викторину по той же теме заново, без запроса к модели."""
    query = update.callback_query
    await safe_answer(query)
    if not context.user_data.get("question_list"):
        return await victor_asver(update, context)
    context.user_data["num_quest"] = 0
    context.user_data["win"] = 0
    context.user_data["wrong_answers"] = []
    context.user_data.pop("last_quest_id", None)
    for question in context.user_data["question_list"]:
        if isinstance(question, dict) and isinstance(question.get("answers"), list):
            random.shuffle(question["answers"])
    return await ask_question(update, context)


# -----------------------------------------------------------
async def back(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """«Назад» ведёт в ту же тему, а не в главное меню."""
    return await go_back(update, context)
