"""Общий кэш пересказов: один текст на книгу и тему для всех учеников.

Личный кэш ``topic_context_cache`` хранит контекст главы отдельно для каждого
пользователя, поэтому одну и ту же главу каждый ученик оплачивает заново.
Пересказ от ученика не зависит, поэтому ключ здесь — пара (учебник, тема):
повторный показ не тратит токены вообще.
"""

from __future__ import annotations

import logging

import aiosqlite

from db import textbook_crud

logger = logging.getLogger(__name__)

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS summary_cache (
    textbook_id INTEGER NOT NULL,
    topic_title TEXT NOT NULL,
    summary TEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (textbook_id, topic_title)
)
"""


def _topic_key(topic_title: str) -> str:
    """Название темы без лишних пробелов — так же, как его хранит база."""
    return " ".join(str(topic_title or "").split())


async def get_summary(textbook_id: int, topic_title: str) -> str | None:
    """Вернуть готовый пересказ главы или None, если его ещё нет."""
    key = _topic_key(topic_title)
    if not key:
        return None
    async with aiosqlite.connect(textbook_crud.DB_PATH) as db:
        await db.execute(_CREATE_TABLE)
        cursor = await db.execute(
            "SELECT summary FROM summary_cache WHERE textbook_id = ? AND topic_title = ?",
            (int(textbook_id), key),
        )
        row = await cursor.fetchone()
        await db.commit()
    return row[0] if row and row[0] else None


async def put_summary(textbook_id: int, topic_title: str, summary: str) -> None:
    """Сохранить пересказ; повторная запись заменяет прежний текст."""
    key = _topic_key(topic_title)
    text = str(summary or "").strip()
    if not key or not text:
        return
    async with aiosqlite.connect(textbook_crud.DB_PATH) as db:
        await db.execute(_CREATE_TABLE)
        await db.execute(
            "INSERT INTO summary_cache (textbook_id, topic_title, summary) VALUES (?, ?, ?)"
            " ON CONFLICT(textbook_id, topic_title) DO UPDATE SET summary = excluded.summary",
            (int(textbook_id), key, text),
        )
        await db.commit()
