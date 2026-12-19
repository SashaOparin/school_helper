"""Безопасные ответы на callback и правка сообщений.

Кнопка в сообщении старше ~10 минут приходит с просроченным callback:
Telegram отвечает на ``answer()`` ошибкой BadRequest, а ``edit_message_text``
отказывает, если сообщение уже нельзя править. Ученик не должен видеть
«Не удалось выполнить действие» из-за такого нажатия, поэтому:

* :func:`safe_answer` глотает BadRequest просроченного callback и сетевые
  сбои (``NetworkError``/``TimedOut``) — ответ на нажатие не должен ронять
  сценарий;
* :func:`safe_edit` сначала правит сообщение, при «message is not modified»
  молча выходит, при любом другом BadRequest присылает новый экран
  ответом на то же сообщение, а при сетевом сбое оставляет экран как есть.

Аргументы ``safe_edit`` те же, что у ``query.edit_message_text``: текст можно
передать и позиционно, и именованным аргументом — стиль вызова сохраняется.

Важно: в python-telegram-bot 22.x ``BadRequest`` наследуется от
``NetworkError``, поэтому ``BadRequest`` перехватывается первым — иначе
«message is not modified» попал бы в сетевую ветку.
"""

from __future__ import annotations

import html
import logging
import re

from telegram.error import BadRequest, NetworkError, TelegramError

logger = logging.getLogger(__name__)

NOT_MODIFIED = "not modified"

# Модель оборачивает ответы в <tg-spoiler>...</tg-spoiler>, внутрь попадает
# математика вида «k<0» — Telegram принимает её за начало тега.
_SPOILER_TAG = re.compile(r"</?tg-spoiler>")


def escape_keeping_spoilers(text: str) -> str:
    """Экранировать HTML в тексте модели, сохранив только ``tg-spoiler``.

    Ответ приходит в разметке вида ``1.<tg-spoiler>ответ</tg-spoiler>``, но с
    символами ``<`` и ``>`` внутри, например «k<0». Без экранирования
    ``parse_mode="HTML"`` даёт ``BadRequest: unsupported start tag``. Теги
    спойлера снимаются до экранирования и возвращаются как есть.
    """
    parts = _SPOILER_TAG.split(text)
    tags = _SPOILER_TAG.findall(text)
    chunks: list[str] = []
    for index, part in enumerate(parts):
        chunks.append(html.escape(part, quote=False))
        if index < len(tags):
            chunks.append(tags[index])
    return "".join(chunks)



def _is_not_modified(error: BadRequest) -> bool:
    """Повторная отрисовка того же экрана — не ошибка."""
    return NOT_MODIFIED in str(error).lower()


async def safe_answer(query, text: str | None = None, **kwargs) -> bool:
    """Ответить на callback; просроченный callback молча пропустить.

    Возвращает True, если Telegram принял ответ, и False, если callback уже
    недействителен — обработчик в этом случае продолжает сценарий.
    """
    if query is None:
        return False
    try:
        if text is None:
            await query.answer(**kwargs)
        else:
            await query.answer(text, **kwargs)
    except BadRequest as error:
        logger.debug("Ответ на callback пропущен: %s", error)
        return False
    except NetworkError as error:
        # Сеть подвела: нажатие не подтверждено, но сценарий продолжается.
        # В лог — только тип: текст ошибки может содержать куски запроса.
        logger.warning("Ответ на callback не доставлен: %s", type(error).__name__)
        return False
    return True


async def safe_edit(query, *args, **kwargs):
    """Отредактировать сообщение под кнопкой, не роняя сценарий.

    Возвращает новое сообщение, если правка не удалась и экран пришлось
    отправить заново; иначе None.
    """
    if query is None:
        return None
    try:
        await query.edit_message_text(*args, **kwargs)
        return None
    except BadRequest as error:
        # BadRequest — подкласс NetworkError, поэтому проверяется первым.
        if _is_not_modified(error):
            return None
        logger.debug("Сообщение не удалось изменить: %s", error)
    except NetworkError as error:
        # Исход правки неизвестен: повторный экран мог бы задвоиться, а экран
        # важнее — обработчик продолжает сценарий без исключения.
        logger.warning("Правка сообщения не доставлена: %s", type(error).__name__)
        return None
    return await _send_new(query, *args, **kwargs)


async def _send_new(query, *args, **kwargs):
    """Повторить экран новым сообщением: старое уже не редактируется."""
    message = getattr(query, "message", None)
    if message is None:
        logger.debug("Нечем ответить на старое сообщение: query.message пуст")
        return None
    text = kwargs.get("text", args[0] if args else "")
    reply_markup = kwargs.get("reply_markup", args[1] if len(args) > 1 else None)
    extra = {
        key: value
        for key, value in kwargs.items()
        if key not in ("text", "reply_markup")
    }
    try:
        return await message.reply_text(text, reply_markup=reply_markup, **extra)
    except TelegramError as error:
        logger.warning("Не удалось отправить новое сообщение: %s", error)
        return None


async def clear_screen_photos(context) -> None:
    """Удалить фотографии и части главы, очистив их идентификаторы."""
    data = getattr(context, "user_data", None)
    if not isinstance(data, dict):
        return
    photo_ids = data.pop("chapter_photo_ids", [])
    for chat_id, message_id in photo_ids:
        try:
            await context.bot.delete_message(chat_id, message_id)
        except Exception as error:  # noqa: BLE001 — удаление косметическое
            logger.debug("Фотография главы не удалена: %s", error)
    # Части полной главы: иначе «Назад» оставляет их висеть в чате.
    part_chat_id = data.pop("chapter_parts_chat_id", None)
    part_ids = data.pop("chapter_part_ids", [])
    if part_chat_id is not None:
        for message_id in part_ids:
            try:
                await context.bot.delete_message(part_chat_id, message_id)
            except Exception as error:  # noqa: BLE001
                logger.debug("Часть главы не удалена: %s", error)
