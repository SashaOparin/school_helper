"""Экраны трёхуровневой структуры учебника: глава → параграф → пункт.

Работает поверх таблицы ``toc_nodes`` (см. ``services/toc_store.py``). Старые
экраны тем остаются на месте: сюда попадают только книги, у которых дерево
разобрано. В карточке пункта — теория, упражнения и краткий пересказ; теория и
упражнения читаются из базы, модель для них не вызывается.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3

import aiosqlite
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from config.states import GPT, MAIN_MENU
from db import textbook_crud
from handlers.nav import MODE, push
from handlers.ui import safe_answer, safe_edit
from services import llm, summary_cache
from services import book_pages
from services.toc_store import (
    build_for_book,
    done_nodes,
    ensure_tables,
    is_usable,
    load_tree,
    mark_done,
    unmark_done,
)

logger = logging.getLogger(__name__)

TEXT_CHUNK = 3500
LEVEL_NAMES = {"chapter": "Глава", "section": "Параграф", "item": "Пункт"}

_IMAGE_MARKDOWN_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")


def _strip_images(text: str) -> str:
    """Убрать markdown-картинки: в тексте они выглядят как ссылки-мусор."""
    cleaned = _IMAGE_MARKDOWN_RE.sub("", text or "")
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()

#: Книги, где страницы показываем вместо текста. Сейчас — все: распознанный
#: текст теряет формулы, «столбики» и порядок картинок.
PAGED_SUBJECTS = {"Физика"}


def _page_caption(section: dict, index: int, total: int) -> str:
    suffix = f" · стр. {index} из {total}" if total > 1 else ""
    return f"§ {section['number']}. {section['title']}{suffix}"


async def _delete_page_photos(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    ids = context.user_data.pop("page_photo_ids", [])
    for message_id in ids:
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
        except Exception:  # старые сообщения Telegram удалять не даёт
            continue


async def _send_section_photos(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    textbook_id: int,
    section: dict,
) -> bool:
    """Отправить страницы параграфа картинками JPG (альбомами по 10)."""
    try:
        paths = await asyncio.to_thread(
            book_pages.node_images,
            textbook_id,
            int(section["id"]),
        )
        if not paths:
            paths = await asyncio.to_thread(
                book_pages.section_images,
                textbook_id,
                section["number"],
                section["title"],
            )
    except Exception:
        logger.exception("Не удалось подготовить страницы § %s", section.get("number"))
        return False
    if not paths:
        return False
    from telegram import InputMediaPhoto

    chat_id = update.effective_chat.id
    await _delete_page_photos(context, chat_id)
    sent: list[int] = []
    total = len(paths)
    for start in range(0, total, 10):
        chunk = paths[start : start + 10]
        if len(chunk) == 1:
            # Telegram не принимает альбом из одного фото.
            with open(chunk[0], "rb") as stream:
                message = await context.bot.send_photo(chat_id=chat_id, photo=stream)
            sent.append(message.message_id)
            continue
        streams = [open(path, "rb") for path in chunk]
        try:
            media = [InputMediaPhoto(stream) for stream in streams]
            messages = await context.bot.send_media_group(chat_id=chat_id, media=media)
            sent.extend(message.message_id for message in messages)
        finally:
            for stream in streams:
                stream.close()
    caption = await context.bot.send_message(
        chat_id=chat_id,
        text=f"§ {section['number']}. {section['title']} — страницы {total}",
    )
    sent.append(caption.message_id)
    context.user_data["page_photo_ids"] = sent
    return True
#: Физика (Белага): в MD нет печатного оглавления, заголовки § в теле потеряны
#: (29 строк на всю книгу) — структура выходит хуже плоского списка тем.
_STRUCTURE_DISABLED: set[str] = {"История"}


def _connect() -> sqlite3.Connection:
    return sqlite3.connect(textbook_crud.DB_PATH)


def with_book_fallback(handler):
    """Обёртка: если после рестарта потерян учебник — восстановить по id узла."""

    async def wrapper(update, context):
        if not context.user_data.get("toc_book"):
            data = str(getattr(getattr(update, "callback_query", None), "data", "") or "")
            numbers = re.findall(r"\d+", data)
            if numbers:
                book = await asyncio.to_thread(_textbook_for_node, int(numbers[-1]))
                if book:
                    context.user_data["toc_book"] = book
        return await handler(update, context)

    wrapper.__name__ = getattr(handler, "__name__", "wrapped")
    return wrapper


def _textbook_for_node(node_id: int) -> int:
    """Учебник по id узла: нужен, когда после рестарта потерян toc_book."""
    connection = sqlite3.connect(f"file:{textbook_crud.DB_PATH}?mode=ro", uri=True)
    try:
        row = connection.execute(
            "SELECT textbook_id FROM toc_nodes WHERE id = ?", (int(node_id),)
        ).fetchone()
    finally:
        connection.close()
    return int(row[0]) if row else 0


async def _load(textbook_id: int) -> list[dict]:
    """Узлы книги; при первом обращении дерево собирается из MD."""
    if int(textbook_id or 0) <= 0:
        # Экран без выбранного учебника: строить нечего и нельзя — иначе
        # build_for_book выбросит SystemExit и уронит поллер.
        return []

    def work() -> list[dict]:
        connection = _connect()
        try:
            nodes = load_tree(connection, textbook_id)
            if not nodes:
                try:
                    build_for_book(textbook_id)
                except (SystemExit, OSError, sqlite3.Error):
                    logger.info("Структура книги %s не собрана", textbook_id)
                    return []
                nodes = load_tree(connection, textbook_id)
            return nodes
        finally:
            connection.close()

    return await asyncio.to_thread(work)


async def has_structure(textbook_id: int) -> bool:
    """Есть ли у книги годная структура; при отсутствии — собрать и проверить."""
    def work() -> bool:
        connection = _connect()
        try:
            ensure_tables(connection)
            subject_row = connection.execute(
                "SELECT subject FROM textbooks WHERE id = ?", (int(textbook_id),)
            ).fetchone()
            subject = (subject_row[0] if subject_row else "") or ""
            if subject in _STRUCTURE_DISABLED:
                # Парсер этой книги ещё переделывается: не показываем сырое.
                return False
            verdict = connection.execute(
                "SELECT ok FROM structure_ok WHERE textbook_id = ?", (int(textbook_id),)
            ).fetchone()
            if verdict is not None and not int(verdict[0]):
                # Автопроверка: разбор беднее печатного оглавления.
                return False
            row = connection.execute(
                "SELECT 1 FROM toc_nodes WHERE textbook_id = ? AND level IN ('chapter', 'section') LIMIT 1",
                (int(textbook_id),),
            ).fetchone()
        finally:
            connection.close()
        if not row:
            try:
                build_for_book(int(textbook_id))
            except (SystemExit, OSError, sqlite3.Error):
                logger.info("Структура книги %s не собрана", textbook_id, exc_info=True)
                return False
        connection = _connect()
        try:
            return is_usable(connection, int(textbook_id))
        finally:
            connection.close()

    return await asyncio.to_thread(work)


def _chunks(text: str, limit: int = TEXT_CHUNK) -> list[str]:
    """Порезать длинный текст по абзацам, не разрывая слова."""
    text = (text or "").strip()
    if not text:
        return []
    parts: list[str] = []
    rest = text
    while rest:
        if len(rest) <= limit:
            parts.append(rest)
            break
        cut = rest.rfind("\n\n", 0, limit)
        if cut < limit * 0.5:
            cut = rest.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        parts.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    return parts


def _fit_message(text: str, limit: int = 3800) -> str:
    """Обрезать только под жёсткий лимит Telegram и только по границе фразы."""
    text = text or ""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    for sep in (". ", "! ", "? ", "\n"):
        pos = cut.rfind(sep)
        if pos > limit * 0.6:
            return cut[: pos + 1].rstrip()
    return cut.rstrip()


async def _show(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, markup) -> None:
    """Показать экран: правка сообщения под кнопкой или новое сообщение."""
    text = _fit_message(text)
    query = getattr(update, "callback_query", None)
    if query is not None:
        await safe_edit(query, text=text, reply_markup=markup, parse_mode=None)
        return
    await context.bot.send_message(
        chat_id=update.effective_chat.id, text=text, reply_markup=markup
    )


def _chapters_markup(nodes: list[dict], textbook_id: int) -> InlineKeyboardMarkup:
    rows = []
    for node in nodes:
        if node["level"] != "chapter":
            continue
        title = f"Глава {node['number']}. {node['title']}"[:60]
        rows.append([InlineKeyboardButton(title, callback_data=f"tocch:{node['id']}")])
    rows.append([InlineKeyboardButton("Темы по параграфам", callback_data=f"legacytopics:{textbook_id}")])
    rows.append([InlineKeyboardButton("В меню", callback_data="main_menu")])
    return InlineKeyboardMarkup(rows)


def _sections_markup(nodes: list[dict], chapter_id: int) -> InlineKeyboardMarkup:
    rows = []
    for node in nodes:
        if node["level"] != "section" or node["parent_id"] != chapter_id:
            continue
        title = f"§ {node['number']}. {node['title']}"[:60]
        rows.append([InlineKeyboardButton(title, callback_data=f"tocsec:{node['id']}")])
    rows.append([InlineKeyboardButton("Назад", callback_data="tocback:0")])
    return InlineKeyboardMarkup(rows)


def _items_markup(nodes: list[dict], section_id: int) -> InlineKeyboardMarkup:
    rows = []
    for node in nodes:
        if node["level"] != "item" or node["parent_id"] != section_id:
            continue
        title = f"{node['number']}. {node['title']}"[:60]
        rows.append([InlineKeyboardButton(title, callback_data=f"tocit:{node['id']}")])
    rows.append([InlineKeyboardButton("Назад", callback_data=f"tocback:{section_id}")])
    return InlineKeyboardMarkup(rows)


def _standard_markup(node_id: int, section_id: int) -> InlineKeyboardMarkup:
    """Один и тот же список кнопок для любой книги и любого уровня."""
    full_chapter_id = section_id or node_id
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✓ Уже прошёл — скрыть из списка", callback_data=f"tocdone:{node_id}")],
            [InlineKeyboardButton("Викторина", callback_data=f"tocmode:quiz:{node_id}")],
            [InlineKeyboardButton("Подготовиться к контрольной", callback_data=f"tocmode:ktrl:{node_id}")],
            [InlineKeyboardButton("Спросить у Ассистента", callback_data=f"tocmode:ask:{node_id}")],
            [InlineKeyboardButton("Пересказать кратко главу", callback_data=f"tocs:{node_id}")],
            [InlineKeyboardButton("Показать главу полностью", callback_data=f"tocb:{full_chapter_id}")],
            [InlineKeyboardButton("Показать главу полностью (страницами)", callback_data=f"tocpdf:{node_id}")],
            [InlineKeyboardButton("Другая тема", callback_data="tocflat:0")],
            [InlineKeyboardButton("В меню", callback_data="main_menu")],
        ]
    )


def _item_markup(item_id: int, has_exercises: bool, section_id: int | None = None) -> InlineKeyboardMarkup:
    return _standard_markup(item_id, section_id or 0)




def _leaf_markup(node_id: int, has_exercises: bool, parent_id: int) -> InlineKeyboardMarkup:
    """Лист-параграф: ровно то же меню, что у всех книг — без своих кнопок."""
    return _standard_markup(node_id, node_id)


def _node(nodes: list[dict], node_id: int) -> dict | None:
    for node in nodes:
        if node["id"] == node_id:
            return node
    return None


def _parent_id(nodes: list[dict], node: dict) -> int:
    """Куда ведёт «Назад» из карточки пункта: его параграф."""
    parent = _node(nodes, node.get("parent_id") or 0)
    return parent["parent_id"] if parent else 0


FLAT_PAGE_SIZE = 8


def detect_kind(nodes: list[dict]) -> str:
    """Тип структуры книги: simple (только §), chapters (главы+§), detailed (+пункты)."""
    chapters = [node for node in nodes if node["level"] == "chapter"]
    sections = [node for node in nodes if node["level"] == "section"]
    items = [node for node in nodes if node["level"] == "item"]
    if items:
        return "detailed"
    if chapters and sections:
        return "chapters"
    if sections:
        return "simple"
    return "none"


def _flat_entries(
    nodes: list[dict],
    topic_index: dict[int, int] | None = None,
    title_index: dict[str, int] | None = None,
) -> list[tuple[str, str, int]]:
    """Плоский список меню книги; строки ведут в проверенную карточку темы."""
    chapter_by_id = {int(node["id"]): node for node in nodes if node["level"] == "chapter"}
    items_by_parent: dict[int, list[dict]] = {}
    for node in nodes:
        if node["level"] == "item":
            items_by_parent.setdefault(int(node["parent_id"] or 0), []).append(node)
    index_map = topic_index or {}
    by_title = title_index or {}
    entries: list[tuple[str, str, int]] = []
    seen_labels: set[str] = set()

    def section_callback(section: dict) -> str | None:
        index = index_map.get(int(section["number"]))
        if index is None:
            index = by_title.get(str(section["title"]).strip().lower())
        if index is not None:
            return f"t:{index}"
        # Тема не нашлась — покажем текст параграфа напрямую.
        return f"tocb:{section['id']}"

    # Владелец требует один плоский список. Если в книге есть третий уровень
    # (пункты), показываем только его — без строк «Глава» и «§».
    books_with_items = bool(items_by_parent)
    for section in (node for node in nodes if node["level"] == "section"):
        items = items_by_parent.get(int(section["id"]), [])
        chapter = chapter_by_id.get(int(section["parent_id"] or 0))
        if books_with_items:
            for item in items:
                item_label = f"{item['number']}. {item['title']}"
                if item_label in seen_labels:
                    continue
                seen_labels.add(item_label)
                entries.append((item_label, f"tocit:{item['id']}", int(item["id"])))
            continue
        chapter_prefix = (
            f"Глава {chapter['number']}. "
            if chapter and str(chapter.get("number")) not in ("0", "")
            else ""
        )
        section_label = f"{chapter_prefix}§ {section['number']}. {section['title']}"
        if section_label in seen_labels:
            continue
        seen_labels.add(section_label)
        entries.append((section_label, f"tocsec:{section['id']}", int(section["id"])))
        # Блоки заданий, названные в книге («Практические задания», «Задачи»…).
        for node in nodes:
            if node["level"] != "task" or int(node["parent_id"] or 0) != int(section["id"]):
                continue
            label = f"§ {section['number']}. {node['title']}"
            if str(node["title"]).lower().startswith(("дополнительные", "контрольные")):
                # Блок относится к главе целиком, а не к параграфу.
                label = str(node["title"])
            if label in seen_labels:
                continue
            seen_labels.add(label)
            entries.append((label, f"tocb:{node['id']}", int(section["id"])))
    return entries


async def open_flat(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    textbook_id: int,
    page: int = 0,
    show_done: bool = False,
    push_screen: bool = True,
) -> int:
    """Один экран со всем оглавлением: § и пункты подряд, без вложенных меню."""
    nodes = await _load(textbook_id)
    user_id = getattr(getattr(update, "effective_user", None), "id", 0) or 0

    from db.textbook_crud import get_topics_with_progress

    topics = (
        await get_topics_with_progress(int(user_id), int(textbook_id))
        if user_id
        else []
    )
    index_by_section: dict[int, int] = {}
    index_by_title: dict[str, int] = {}
    for index, topic in enumerate(topics):
        title = str(topic.get("title", "")).strip()
        match = re.match(r"§\s*(\d+)\.", title)
        if match:
            index_by_section.setdefault(int(match.group(1)), index)
        cleaned = re.sub(r"^§\s*\d+\s*\.?\s*", "", title).strip().lower()
        if cleaned:
            index_by_title.setdefault(cleaned, index)
    context.user_data["topic_list"] = topics
    context.user_data["topic_textbook_id"] = textbook_id
    context.user_data["toc_book"] = textbook_id
    if push_screen:
        push(update, context, "toc", textbook_id=int(textbook_id), page=int(page))

    entries = _flat_entries(nodes, index_by_section, index_by_title)
    completed: set[int] = set()
    if user_id and entries:
        def read_done() -> set[int]:
            connection = _connect()
            try:
                return done_nodes(connection, int(user_id), int(textbook_id))
            finally:
                connection.close()

        completed = await asyncio.to_thread(read_done)
        if show_done:
            entries = [
                (f"{label} · вернуть", f"tocrestore:{node_id}", node_id)
                for label, _callback, node_id in entries
                if node_id in completed
            ]
        else:
            entries = [entry for entry in entries if entry[2] not in completed]
    if not entries:
        empty_text = (
            "Пройденных тем пока нет." if show_done else "У этой книги структура не распознана."
        )
        await _show(
            update,
            context,
            empty_text,
            InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "К непройденным" if show_done else "В меню",
                            callback_data="tocpd:0" if show_done else "main_menu",
                        )
                    ]
                ]
            ),
        )
        return MAIN_MENU
    context.user_data["toc_book"] = textbook_id
    pages = (len(entries) + FLAT_PAGE_SIZE - 1) // FLAT_PAGE_SIZE
    page = max(0, min(page, pages - 1))
    chunk = entries[page * FLAT_PAGE_SIZE : (page + 1) * FLAT_PAGE_SIZE]
    rows = [
        [InlineKeyboardButton(label[:64], callback_data=callback)]
        for label, callback, _node_id in chunk
    ]
    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton("← Назад", callback_data=f"tocp:{page - 1}"))
    if page + 1 < pages:
        navigation.append(InlineKeyboardButton("Дальше →", callback_data=f"tocp:{page + 1}"))
    if navigation:
        rows.append(navigation)
    rows.append(
        [
            InlineKeyboardButton(
                "К непройденным" if show_done else "Пройденные темы",
                callback_data=f"tocpd:{0 if show_done else 1}",
            )
        ]
    )
    rows.append([InlineKeyboardButton("К предметам", callback_data="nav_back")])
    rows.append([InlineKeyboardButton("В меню", callback_data="main_menu")])
    state = "пройденные" if show_done else "непройденные"
    text = (
        f"Оглавление книги ({detect_kind(nodes)}): {len(entries)} пунктов, {state}, "
        f"страница {page + 1} из {pages}"
    )
    await _show(update, context, text, InlineKeyboardMarkup(rows))
    return MAIN_MENU


async def toggle_done_view(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Переключить список: непройденные ↔ пройденные."""
    query = update.callback_query
    await safe_answer(query)
    try:
        show_done = str(query.data).split(":")[1] == "1"
    except (IndexError, ValueError):
        show_done = True
    textbook_id = int(context.user_data.get("toc_book") or 0)
    return await open_flat(update, context, textbook_id, 0, show_done=show_done)


async def restore_item(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Вернуть пройденный пункт в основной список."""
    query = update.callback_query
    await safe_answer(query)
    try:
        node_id = int(str(query.data).split(":")[1])
    except (IndexError, ValueError):
        return MAIN_MENU
    textbook_id = int(context.user_data.get("toc_book") or 0)
    user_id = getattr(getattr(update, "effective_user", None), "id", 0) or 0

    def write() -> None:
        connection = _connect()
        try:
            unmark_done(connection, int(user_id), int(node_id))
        finally:
            connection.close()

    if user_id:
        await asyncio.to_thread(write)
    return await open_flat(update, context, textbook_id, 0, show_done=True)


async def mark_item_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """«Уже прошёл — скрыть из списка» для пункта оглавления."""
    query = update.callback_query
    await safe_answer(query)
    try:
        node_id = int(str(query.data).split(":")[1])
    except (IndexError, ValueError):
        return MAIN_MENU
    textbook_id = int(context.user_data.get("toc_book") or 0)
    user_id = getattr(getattr(update, "effective_user", None), "id", 0) or 0

    def write() -> None:
        connection = _connect()
        try:
            mark_done(connection, int(user_id), int(node_id))
        finally:
            connection.close()

    if user_id:
        await asyncio.to_thread(write)
    return await open_flat(update, context, textbook_id)


async def open_flat_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """«Другая тема»: вернуть оглавление текущей книги."""
    query = update.callback_query
    await safe_answer(query)
    raw = str(getattr(query, "data", "") or "").split(":")
    try:
        textbook_id = int(raw[1]) if len(raw) > 1 and raw[1].isdigit() else 0
    except (IndexError, ValueError):
        textbook_id = 0
    if not textbook_id:
        # В кнопке стоит заглушка 0 — берём книгу из текущего экрана.
        textbook_id = int(
            context.user_data.get("toc_book")
            or context.user_data.get("topic_textbook_id")
            or 0
        )
    if not textbook_id:
        return MAIN_MENU
    return await open_flat(update, context, textbook_id, 0)


async def render_flat_screen(update: Update, context: ContextTypes.DEFAULT_TYPE, entry: dict) -> int:
    """Нарисовать оглавление книги по записи стека навигации."""
    return await open_flat(
        update,
        context,
        int(entry.get("textbook_id") or context.user_data.get("toc_book") or 0),
        int(entry.get("page") or 0),
        push_screen=False,
    )


async def flip_page(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Листать плоское оглавление."""
    query = update.callback_query
    await safe_answer(query)
    try:
        page = int(str(query.data).split(":")[1])
    except (IndexError, ValueError):
        page = 0
    textbook_id = int(context.user_data.get("toc_book") or 0)
    return await open_flat(update, context, textbook_id, page)


async def open_book(update: Update, context: ContextTypes.DEFAULT_TYPE, textbook_id: int) -> int:
    """Первый экран структуры: список глав книги."""
    nodes = await _load(textbook_id)
    chapters = [node for node in nodes if node["level"] == "chapter"]
    if not chapters:
        await _show(
            update,
            context,
            "У этой книги структура не распознана: не нашёл глав и параграфов.",
            InlineKeyboardMarkup([[InlineKeyboardButton("В меню", callback_data="main_menu")]]),
        )
        return MAIN_MENU
    context.user_data["toc_book"] = textbook_id
    text = f"Структура книги: {len(chapters)} глав. Выберите главу."
    await _show(update, context, text, _chapters_markup(nodes, textbook_id))
    return MAIN_MENU


async def show_chapter(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await safe_answer(query)
    chapter_id = int(str(query.data).split(":")[1])
    textbook_id = int(context.user_data.get("toc_book") or 0)
    nodes = await _load(textbook_id)
    chapter = _node(nodes, chapter_id)
    if chapter is None:
        return await open_book(update, context, textbook_id)
    sections = [
        node
        for node in nodes
        if node["level"] == "section" and node["parent_id"] == chapter_id
    ]
    text = f"Глава {chapter['number']}. {chapter['title']}\nПараграфов: {len(sections)}"
    await _show(update, context, text, _sections_markup(nodes, chapter_id))
    return MAIN_MENU


async def show_section(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await safe_answer(query)
    section_id = int(str(query.data).split(":")[1])
    return await render_section(update, context, section_id)


async def render_section(
    update: Update, context: ContextTypes.DEFAULT_TYPE, section_id: int
) -> int:
    """Экран параграфа: список пунктов или лист с теорией и задачами."""
    textbook_id = int(context.user_data.get("toc_book") or 0)
    nodes = await _load(textbook_id)
    section = _node(nodes, section_id)
    if section is None:
        return await open_book(update, context, textbook_id)
    items = [
        node for node in nodes if node["level"] == "item" and node["parent_id"] == section_id
    ]
    if not items:
        # В книге нет пунктов: параграф сам является листом (теория + задачи).
        text = f"§ {section['number']}. {section['title']}"
        if section["body"]:
            text += f"\n\nТеория: {len(section['body'])} символов"
        if section["exercises"]:
            text += f"\nЗадачи: {len(section['exercises'])} символов"
        await _show(
            update,
            context,
            text,
            _leaf_markup(section_id, bool(section["exercises"]), section.get("parent_id") or 0),
        )
        return MAIN_MENU
    text = f"§ {section['number']}. {section['title']}\nПунктов: {len(items)}"
    await _show(update, context, text, _items_markup(nodes, section_id))
    return MAIN_MENU


async def show_item(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await safe_answer(query)
    item_id = int(str(query.data).split(":")[1])
    return await render_item(update, context, item_id)


async def render_item(
    update: Update, context: ContextTypes.DEFAULT_TYPE, item_id: int
) -> int:
    """Карточка пункта: теория, упражнения и режимы."""
    textbook_id = int(context.user_data.get("toc_book") or 0)
    nodes = await _load(textbook_id)
    item = _node(nodes, item_id)
    if item is None:
        return await open_flat(update, context, textbook_id)
    if item["level"] == "section":
        # Вернулись из полного текста параграфа — показываем его карточку.
        return await render_section(update, context, item_id)
    context.user_data["toc_item"] = item_id
    text = f"{item['number']}. {item['title']}"
    if item["body"]:
        text += f"\n\nТеория: {len(item['body'])} символов"
    if item["exercises"]:
        text += f"\nУпражнения: {len(item['exercises'])} символов"
    await _show(
        update,
        context,
        text,
        _item_markup(item_id, bool(item["exercises"]), 0),
    )
    return MAIN_MENU


async def send_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """«Показать главу полностью» страницами книги: картинки JPG, как в учебнике."""
    query = update.callback_query
    await safe_answer(query)
    node_id = int(str(query.data).split(":")[1])
    textbook_id = int(context.user_data.get("toc_book") or 0)
    if textbook_id <= 0:
        textbook_id = await asyncio.to_thread(_textbook_for_node, node_id)
        context.user_data["toc_book"] = textbook_id
    nodes = await _load(textbook_id)
    node = _node(nodes, node_id)
    if node is None:
        return await open_book(update, context, textbook_id)
    section = node if node["level"] == "section" else _node(nodes, node.get("parent_id") or 0)
    target = node if (node.get("page_start") or node["level"] != "item") else section
    if section is None:
        await _show(
            update,
            context,
            "Для этой кнопки не нашёл параграф книги.",
            InlineKeyboardMarkup([[InlineKeyboardButton("Назад", callback_data="tocflat:0")]]),
        )
        return MAIN_MENU
    if not await _send_section_photos(update, context, textbook_id, target or section):
        await _show(
            update,
            context,
            "Не удалось собрать страницы книги — попробуйте другую тему.",
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("Назад", callback_data=f"tocsec:{section['id']}")]]
            ),
        )
        return MAIN_MENU
    # Карточку с кнопками переносим под картинки: иначе меню висит выше страниц.
    await _move_card_below_pages(update, context, node, section, nodes)
    return MAIN_MENU


async def _move_card_below_pages(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    node: dict,
    section: dict,
    nodes: list[dict],
) -> None:
    """Удалить старую карточку и прислать её заново — под отправленными страницами."""
    query = update.callback_query
    chat_id = update.effective_chat.id
    if query is not None and query.message is not None:
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=query.message.message_id)
        except Exception:
            pass
    if node["level"] == "item":
        markup = _standard_markup(int(node["id"]), int(section["id"]))
        text = f"{node['number']}. {node['title']}"
    else:
        markup = _leaf_markup(int(node["id"]), bool(node.get("exercises")), int(node.get("parent_id") or 0))
        text = f"§ {node['number']}. {node['title']}"
    await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)


async def send_body(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Теория пункта: только текст из книги, без модели."""
    query = update.callback_query
    await safe_answer(query)
    item_id = int(str(query.data).split(":")[1])
    textbook_id = int(context.user_data.get("toc_book") or 0)
    nodes = await _load(textbook_id)
    item = _node(nodes, item_id)
    body_text = _strip_images(item["body"]) if item is not None else ""
    exercises_text = _strip_images(item["exercises"]) if item is not None else ""
    if item is not None and not body_text and item["level"] == "section":
        # У § текст часто разложен по пунктам: собираем его обратно.
        children = [
            node
            for node in nodes
            if node["level"] == "item" and node["parent_id"] == item["id"]
        ]
        body_text = "\n\n".join(
            f"{child['number']}. {child['title']}\n{_strip_images(child['body'])}".strip()
            for child in children
            if child.get("body")
        )
        exercises_text = "\n\n".join(
            _strip_images(child["exercises"])
            for child in children
            if child.get("exercises")
        )
        if not body_text and not exercises_text:
            body_text = _strip_images(item.get("body") or "")
    if not body_text and not exercises_text:
        await _show(
            update,
            context,
            "В этом пункте не нашёл текста теории.",
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("Назад", callback_data=f"tocit:{item_id}")]]
            ),
        )
        return MAIN_MENU
    parts = _chunks(body_text or "…")
    if exercises_text:
        # Упражнения — часть пункта, как в книге: отдельной строки в меню нет.
        parts = _chunks((body_text.rstrip() + "\n\nУпражнения\n\n" + exercises_text).strip())
    markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Назад", callback_data=f"tocit:{item_id}")]]
    )
    for number, part in enumerate(parts, start=1):
        suffix = f"\n\nЧасть {number} из {len(parts)}" if len(parts) > 1 else ""
        await context.bot.send_message(
            chat_id=update.effective_chat.id, text=part + suffix, reply_markup=markup
        )
    return MAIN_MENU


async def send_exercises(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Упражнения пункта: текст заданий, без модели."""
    query = update.callback_query
    await safe_answer(query)
    item_id = int(str(query.data).split(":")[1])
    textbook_id = int(context.user_data.get("toc_book") or 0)
    nodes = await _load(textbook_id)
    item = _node(nodes, item_id)
    if item is None or not item["exercises"]:
        await _show(
            update,
            context,
            "Упражнений по этому пункту не нашёл.",
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("Назад", callback_data=f"tocit:{item_id}")]]
            ),
        )
        return MAIN_MENU
    parts = _chunks(item["exercises"])
    push(update, context, "toc", textbook_id=textbook_id, page=0)
    markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Назад", callback_data="nav_back")]]
    )
    for number, part in enumerate(parts, start=1):
        suffix = f"\n\nЧасть {number} из {len(parts)}" if len(parts) > 1 else ""
        await context.bot.send_message(
            chat_id=update.effective_chat.id, text=part + suffix, reply_markup=markup
        )
    return MAIN_MENU


async def send_summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Краткий пересказ пункта: один вызов модели, дальше — общий кэш."""
    query = update.callback_query
    await safe_answer(query)
    item_id = int(str(query.data).split(":")[1])
    textbook_id = int(context.user_data.get("toc_book") or 0)
    key = f"item:{item_id}"
    markup = InlineKeyboardMarkup(
        [[InlineKeyboardButton("Назад", callback_data=f"tocit:{item_id}")]]
    )
    cached = await summary_cache.get_summary(textbook_id, key)
    if cached:
        await _show(update, context, cached, markup)
        return MAIN_MENU
    from handlers.topic_menu import (
        SUMMARY_SYSTEM,
        summary_max_tokens,
        summary_target,
    )

    nodes = await _load(textbook_id)
    item = _node(nodes, item_id)
    if item is None or not item["body"]:
        await _show(update, context, "Не нашёл текст пункта для пересказа.", markup)
        return MAIN_MENU
    target = summary_target(len(item["body"]))
    try:
        summary = (
            await asyncio.wait_for(
                llm.ask(
                    system=SUMMARY_SYSTEM.format(limit=target),
                    user=_strip_images(item["body"]),
                    max_tokens=summary_max_tokens(target),
                ),
                timeout=90,
            )
        ).strip()
    except (llm.LLMError, asyncio.TimeoutError) as exc:
        logger.warning("Пересказ пункта: %s", type(exc).__name__)
        await _show(update, context, "Модель не ответила. Попробуйте позже.", markup)
        return MAIN_MENU
    if not summary:
        await _show(update, context, "Не удалось подготовить пересказ.", markup)
        return MAIN_MENU
    await summary_cache.put_summary(textbook_id, key, summary)
    await _show(update, context, summary, markup)
    return MAIN_MENU


async def start_mode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Викторина/контрольная/ассистент из оглавления — старым движком.

    Режимы работают с темой из ``topics``, поэтому находим параграф пункта и
    соответствующую тему по номеру. ``query.data`` менять нельзя: PTB хранит
    CallbackQuery неизменяемым, поэтому обработчики вызываем напрямую.
    """
    query = update.callback_query
    await safe_answer(query)
    parts = str(getattr(query, "data", "") or "").split(":")
    if len(parts) != 3 or parts[0] != "tocmode" or not parts[2].isdigit():
        return MAIN_MENU
    mode, node_id = parts[1], int(parts[2])
    textbook_id = int(context.user_data.get("toc_book") or 0)
    nodes = await _load(textbook_id)
    node = _node(nodes, node_id)
    if node is None:
        return await open_flat(update, context, textbook_id)
    section = node if node["level"] == "section" else _node(nodes, node.get("parent_id") or 0)
    if section is None:
        return await open_flat(update, context, textbook_id)

    from db.textbook_crud import get_topics_with_progress
    from handlers import topic_menu
    from handlers.trening_handlers import hp_kontrol
    from handlers.victorina_handlers import victor_asver

    user_id = getattr(getattr(update, "effective_user", None), "id", None)
    if user_id is None:
        return MAIN_MENU
    topics = await get_topics_with_progress(user_id, textbook_id)
    wanted = f"§ {section['number']}."
    index = next(
        (
            number
            for number, topic in enumerate(topics)
            if str(topic.get("title", "")).strip().startswith(wanted)
        ),
        None,
    )
    if index is None and str(section.get("title") or "").strip():
        wanted_title = str(section["title"]).strip().casefold()
        index = next(
            (
                number
                for number, topic in enumerate(topics)
                if wanted_title in str(topic.get("title", "")).casefold()
            ),
            None,
        )
    if index is None:
        await _show(
            update,
            context,
            "Для этого параграфа нет темы в учебнике — режим недоступен.",
            InlineKeyboardMarkup(
                [[InlineKeyboardButton("Назад", callback_data=f"tocp:0")]]
            ),
        )
        return MAIN_MENU
    topic = topics[index]
    title = str(topic.get("title") or "Без названия")
    context.user_data["topic_list"] = topics
    context.user_data["topic_title"] = title
    context.user_data["topic_textbook_id"] = textbook_id
    push(
        update,
        context,
        MODE,
        mode=mode,
        topic_index=int(index),
        topic_id=topic.get("id"),
        title=title,
    )
    if mode == "quiz":
        return await victor_asver(update, context)
    if mode == "ktrl":
        return await hp_kontrol(update, context)
    # ассистент: вопрос задаётся уже внутри темы
    await _show(
        update,
        context,
        f"Тема: {title}\n\nНапишите вопрос по этой теме — отвечу, опираясь на учебник.",
        InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("Тема пройдена", callback_data=f"tdone:{topic['id']}")],
                [InlineKeyboardButton("Назад", callback_data="nav_back")],
                [InlineKeyboardButton("В меню", callback_data="main_menu")],
            ]
        ),
    )
    return GPT


async def go_back(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """«Назад» из списка параграфов и карточки пункта."""
    query = update.callback_query
    await safe_answer(query)
    target = int(str(query.data).split(":")[1])
    textbook_id = int(context.user_data.get("toc_book") or 0)
    nodes = await _load(textbook_id)
    if target <= 0:
        return await open_flat(update, context, textbook_id)
    node = _node(nodes, target)
    if node is None:
        return await open_flat(update, context, textbook_id)
    # «Назад» из карточки пункта/параграфа — к полному оглавлению.
    return await open_flat(update, context, textbook_id)
