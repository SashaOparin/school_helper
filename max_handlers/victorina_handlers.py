import json

from maxapi.context import MemoryContext
from maxapi.types import MessageCallback, MessageCreated
from maxapi.types.attachments.buttons import CallbackButton
from maxapi.utils.inline_keyboard import InlineKeyboardBuilder

from db.victorina_crud import create_victorina, get_victorina
from max_handlers.main_menu_handlers import build_back_menu, send_main_menu
from max_handlers.max_states import MaxStates
from services import llm

max_bot = None


# Передаем объект бота из main_max.py
def set_bot(bot):
    global max_bot
    max_bot = bot


# Вход в викторину
async def victor_topic(event: MessageCallback, context: MemoryContext):
    await context.set_state(MaxStates.get_victor_topic)
    await event.answer()
    await event.message.delete()
    await event.message.answer(
        text="Введите название темы для викторины",
        attachments=[build_back_menu()],
    )


# Генерируем или достаем викторину из БД
async def victor_answer(event: MessageCreated, context: MemoryContext):
    tema = (event.message.body.text or "").strip()
    data = await context.get_data()
    class_user = data.get("class_user")

    await event.message.answer("Придумываю викторину 😉")

    question_list = await get_victorina(class_num=class_user, topic=tema)
    cache_miss = not question_list

    answer_text = ""
    if cache_miss:
        answer_text = await llm.ask(
            system=(
                f"Сделай викторину за {class_user} класс на тему, которую скажет пользователь. "
                "В викторине должно быть пять вопросов.Ответы должны быть не более 32 символов. "
                "Формат ответа должен быть следующий:"
                + '{"victorina":[{"question":"...", "answers":["...","...","...","..."], "correct_answer":".."}]}'
                + "\nНИЧЕГО КРОМЕ ЭТОГО НЕ ПИШИ"
            ),
            user=tema,
            max_tokens=2000,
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
        await event.message.answer("Некорректная викторина. Выбери другую тему.")
        return

    if cache_miss:
        await create_victorina(class_num=class_user, topic=tema, question_list=question_list)

    await context.update_data(question_list=question_list, num_quest=0, win=0, last_result_mid=None)
    await context.set_state(MaxStates.get_victor_answer)
    await ask_question(event.message, context)


# Отправляем текущий вопрос викторины
async def ask_question(message, context: MemoryContext):
    data = await context.get_data()
    question_list = data["question_list"]
    num_quest = data["num_quest"]
    question = question_list[num_quest]

    builder = InlineKeyboardBuilder()
    for i, answer in enumerate(question["answers"]):
        builder.row(CallbackButton(text=answer, payload=f"victor_answer:{num_quest}:{i}"))

    await message.answer(
        text=question["question"],
        attachments=[builder.as_markup()],
    )


# Проверяем ответ викторины
async def get_answer(event: MessageCallback, context: MemoryContext):
    data = await context.get_data()
    await event.answer()

    # разбираем payload до обработки: старый/чужой ответ не должен менять счёт
    try:
        prefix, n, i = (event.callback.payload or "").split(":")
        if prefix != "victor_answer" or int(n) != data.get("num_quest"):
            return
        answers = data["question_list"][int(n)]["answers"]
        if not 0 <= int(i) < len(answers):
            return
        selected_answer = answers[int(i)]
    except (ValueError, KeyError, IndexError, TypeError):
        return

    question_list = data["question_list"]
    num_quest = data["num_quest"]
    win = data.get("win", 0)
    last_result_mid = data.get("last_result_mid")
    current_question = question_list[num_quest]
    current_mid = event.message.body.mid

    # Удаляем прошлое сообщение "Правильный/Неправильный", как в TG-версии
    if last_result_mid:
        await max_bot.delete_message(message_id=last_result_mid)

    result_text = "Неправильный ответ"
    if selected_answer == current_question["correct_answer"]:
        win += 1
        result_text = "Правильный ответ"

    num_quest += 1

    if num_quest < len(question_list):
        # Убираем старые кнопки у уже отвеченного вопроса
        await event.message.edit(result_text, attachments=[])
        await context.update_data(num_quest=num_quest, win=win, last_result_mid=current_mid)
        await ask_question(event.message, context)
        return

    await event.message.edit(text=f"Количество правильных ответов - {win}/5", attachments=[])
    await context.update_data(last_result_mid=None)
    await send_main_menu(event.message, context)
