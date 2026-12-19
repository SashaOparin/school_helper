"""Стек экранов: «Назад» ведёт на уровень выше, а не в главное меню.

Уровни: menu → subjects → topics → topic → mode.

`push()` кладёт экран в ``context.user_data["nav_stack"]`` и отбрасывает
экраны того же и более глубокого уровня, поэтому стек всегда описывает
путь сверху вниз. `pop()` снимает верхний экран. `go_back()` снимает
текущий экран и рисует предыдущий; пустой стек означает главное меню.

Ни один путь не должен падать: у callback может не быть сообщения
(``message=None`` или ``InaccessibleMessage``), а в ``user_data`` может не
быть ни стека, ни списка тем — тогда экран показывается новым сообщением.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

from telegram import InaccessibleMessage, InlineKeyboardButton, Update
from telegram.ext import ContextTypes

from handlers.ui import clear_screen_photos, safe_answer

logger = logging.getLogger(__name__)

NAV_KEY = "nav_stack"

MENU = "menu"
SUBJECTS = "subjects"
TOPICS = "topics"
TOPIC = "topic"
MODE = "mode"
TOC = "toc"

_LEVELS = {MENU: 0, SUBJECTS: 1, TOPICS: 2, TOC: 2, TOPIC: 3, MODE: 4}


def _user_data(context: ContextTypes.DEFAULT_TYPE) -> dict | None:
    """user_data может быть None у update без пользователя."""
    data = getattr(context, "user_data", None)
    return data if isinstance(data, dict) else None


def _stack(context: ContextTypes.DEFAULT_TYPE) -> list[dict]:
    """Список стека; создаёт пустой, если его ещё нет или он испорчен."""
    data = _user_data(context)
    if data is None:
        return []
    stack = data.get(NAV_KEY)
    if not isinstance(stack, list):
        stack = []
        data[NAV_KEY] = stack
    return stack


def push(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    screen: str,
    **params,
) -> dict:
    """Положить экран в стек, отбросив этот и более глубокие уровни."""
    level = _LEVELS.get(screen, len(_LEVELS))
    stack = _stack(context)
    while stack and not isinstance(stack[-1], dict):
        stack.pop()
    while stack and _LEVELS.get(stack[-1].get("screen"), -1) >= level:
        stack.pop()
    entry = {"screen": screen, **params}
    stack.append(entry)
    return entry


def pop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> dict | None:
    """Снять верхний экран; None, если стек пуст."""
    stack = _stack(context)
    if stack and not isinstance(stack[-1], dict):
        stack.pop()
        return None
    return stack.pop() if stack else None


def current(context: ContextTypes.DEFAULT_TYPE) -> dict | None:
    """Верхний экран без изменения стека."""
    stack = _stack(context)
    if not stack or not isinstance(stack[-1], dict):
        return None
    return stack[-1]


def mode_exit_buttons(context: ContextTypes.DEFAULT_TYPE) -> list[InlineKeyboardButton]:
    """Показать «Назад», если из режима есть переход на учебный экран."""
    stack = _stack(context)
    active = current(context) or {}
    buttons = []
    if (
        len(stack) >= 2
        and active.get("screen") == MODE
        and isinstance(stack[-2], dict)
        and stack[-2].get("screen") in {SUBJECTS, TOPICS, TOPIC}
    ):
        buttons.append(InlineKeyboardButton("Назад", callback_data="nav_back"))
    buttons.append(InlineKeyboardButton("В меню", callback_data="main_menu"))
    return buttons


def _user_id(update: Update) -> int | None:
    """ID ученика из update; None, если пользователя в update нет."""
    user = getattr(update, "effective_user", None)
    if user is None:
        user = getattr(getattr(update, "callback_query", None), "from_user", None)
    user_id = getattr(user, "id", None)
    return user_id if isinstance(user_id, int) else None


def _chat_id(update: Update) -> int | None:
    """Куда показать экран: чат update → чат сообщения → личка ученика."""
    chat_id = getattr(getattr(update, "effective_chat", None), "id", None)
    if isinstance(chat_id, int):
        return chat_id
    message = getattr(getattr(update, "callback_query", None), "message", None)
    chat_id = getattr(message, "chat_id", None)
    if not isinstance(chat_id, int):
        # У InaccessibleMessage есть только message.chat.id.
        chat_id = getattr(getattr(message, "chat", None), "id", None)
    if isinstance(chat_id, int):
        return chat_id
    return _user_id(update)


_MISSING = object()


def editable(query) -> bool:
    """Можно ли править сообщение под кнопкой.

    Для старых сообщений Telegram присылает ``message=None`` или
    :class:`~telegram.InaccessibleMessage`; ``query.edit_message_text`` в этом
    случае поднимает ``TypeError: Cannot edit an inaccessible message``.
    """
    if query is None:
        return False
    if getattr(query, "inline_message_id", None):
        return True
    message = getattr(query, "message", _MISSING)
    if message is _MISSING:
        # Объект без атрибута message (фейк в тестах) — ведём себя как раньше.
        return True
    if message is None:
        return False
    return not isinstance(message, InaccessibleMessage)


def _send_only_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Копия update без callback_query: экран уйдёт новым сообщением.

    Возвращает None, если писать некуда (нет ни чата, ни пользователя).
    """
    query = getattr(update, "callback_query", None)
    chat_id = _chat_id(update)
    user = getattr(update, "effective_user", None) or getattr(query, "from_user", None)
    if chat_id is None or getattr(user, "id", None) is None:
        logger.warning("Нечего показать: в update нет ни чата, ни пользователя")
        return None
    return SimpleNamespace(
        callback_query=None,
        effective_user=user,
        effective_chat=SimpleNamespace(id=chat_id),
        effective_message=None,
        get_bot=lambda: getattr(context, "bot", None),
    )


async def _render_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from handlers.main_menu_handlers import main_menu

    return await main_menu(update, context)


async def _render_subjects(
    update: Update, context: ContextTypes.DEFAULT_TYPE, entry: dict
):
    from db.schedule_crud import get_schedule_items
    from db.textbook_crud import get_textbooks
    from handlers import topic_menu

    user_id = _user_id(update)
    if user_id is None:
        logger.warning("Некуда показать предметы: в update нет пользователя")
        return None
    data = _user_data(context) or {}
    textbooks = data.get("topic_textbooks")
    if not isinstance(textbooks, list) or not textbooks:
        textbooks = await get_textbooks(user_id)
        if isinstance(context.user_data, dict):
            context.user_data["topic_textbooks"] = textbooks
    schedule = data.get("topic_schedule")
    if not isinstance(schedule, list):
        schedule = await get_schedule_items(user_id)
        if isinstance(context.user_data, dict):
            context.user_data["topic_schedule"] = schedule
    return await topic_menu._render_subjects(
        update,
        context,
        textbooks,
        schedule,
        day_offset=entry.get("day_offset", 1),
    )


async def _render_topics(
    update: Update, context: ContextTypes.DEFAULT_TYPE, entry: dict
):
    from db.textbook_crud import get_topics_with_progress
    from handlers import topic_menu

    user_id = _user_id(update)
    if user_id is None:
        logger.warning("Некуда показать темы: в update нет пользователя")
        return None
    data = _user_data(context) or {}
    store = _user_data(context)
    textbook_id = entry.get("textbook_id") or data.get("topic_textbook_id")
    if textbook_id is not None and store is not None:
        store["topic_textbook_id"] = textbook_id
        if not data.get("topic_textbook"):
            book = next(
                (
                    item
                    for item in data.get("topic_textbooks") or []
                    if isinstance(item, dict) and item.get("id") == textbook_id
                ),
                None,
            )
            if book:
                store["topic_textbook"] = book.get("title", "")
    if textbook_id is not None and not data.get("topic_all") and store is not None:
        store["topic_all"] = await get_topics_with_progress(user_id, textbook_id)
    show_done = entry.get("show_done")
    if show_done is None:
        show_done = data.get("topic_show_done", False)
    return await topic_menu._render_topics(
        update, context, page=0, show_done=bool(show_done)
    )


async def _render_topic(
    update: Update, context: ContextTypes.DEFAULT_TYPE, entry: dict
):
    from handlers import topic_menu

    topics = (_user_data(context) or {}).get("topic_list")
    if not isinstance(topics, list) or not topics:
        # Список тем потерян — начинаем с выбора предмета, без исключения.
        return await topic_menu.open_topics(update, context)
    index = entry.get("topic_index")
    topic_id = entry.get("topic_id")
    if topic_id is not None:
        for number, topic in enumerate(topics):
            if isinstance(topic, dict) and topic.get("id") == topic_id:
                index = number
                break
    try:
        index = int(index)
    except (TypeError, ValueError):
        return await topic_menu._render_topics(update, context, page=0)
    if not 0 <= index < len(topics):
        # Список тем потерян — показываем его заново, но без исключения.
        return await topic_menu._render_topics(update, context, page=0)
    return await topic_menu.show_topic_screen(update, context, index)


async def go_back(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Снять текущий экран и показать предыдущий; пустой стек — меню."""
    await clear_screen_photos(context)
    query = getattr(update, "callback_query", None)
    if query is not None:
        await safe_answer(query)

    pop(update, context)
    entry = current(context)
    if entry is None:
        render, args = _render_menu, ()
    elif entry.get("screen") == TOPIC:
        render, args = _render_topic, (entry,)
    elif entry.get("screen") == TOPICS:
        render, args = _render_topics, (entry,)
    elif entry.get("screen") == TOC:
        # Оглавление книги рисуем тем же модулем, что и при первом открытии.
        from handlers.toc_menu import render_flat_screen

        render, args = render_flat_screen, (entry,)
    elif entry.get("screen") == SUBJECTS:
        render, args = _render_subjects, (entry,)
    else:
        render, args = _render_menu, ()

    target = update
    if query is not None and not editable(query):
        # Сообщение под кнопкой недоступно — рисуем экран новым сообщением.
        target = _send_only_update(update, context)
        if target is None:
            return None
    return await render(target, context, *args)
