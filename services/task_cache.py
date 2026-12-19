"""Общий кэш готовых заданий: вопросы контрольной и подобное.

Ключ — (вид задания, учебник, тема). Первый ученик оплачивает генерацию,
остальные получают готовый набор из базы: модель не вызывается.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import aiosqlite

from db import textbook_crud

logger = logging.getLogger(__name__)

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS task_cache (
    kind TEXT NOT NULL,
    textbook_id INTEGER NOT NULL,
    topic_title TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (kind, textbook_id, topic_title)
)
"""


def _topic_key(topic_title: str) -> str:
    return " ".join(str(topic_title or "").split())


async def get_task(kind: str, textbook_id: int, topic_title: str) -> Any | None:
    """Вернуть сохранённое задание (разобранный JSON) или None."""
    key = _topic_key(topic_title)
    if not key:
        return None
    async with aiosqlite.connect(textbook_crud.DB_PATH) as db:
        await db.execute(_CREATE_TABLE)
        cursor = await db.execute(
            "SELECT payload FROM task_cache"
            " WHERE kind = ? AND textbook_id = ? AND topic_title = ?",
            (str(kind), int(textbook_id), key),
        )
        row = await cursor.fetchone()
        await db.commit()
    if not row or not row[0]:
        return None
    try:
        return json.loads(row[0])
    except (TypeError, ValueError):
        logger.warning("Испорченная запись task_cache: %s", kind)
        return None


async def put_task(kind: str, textbook_id: int, topic_title: str, payload: Any) -> None:
    """Сохранить задание; повторная запись заменяет прежнюю."""
    key = _topic_key(topic_title)
    if not key:
        return
    text = json.dumps(payload, ensure_ascii=False)
    async with aiosqlite.connect(textbook_crud.DB_PATH) as db:
        await db.execute(_CREATE_TABLE)
        await db.execute(
            "INSERT INTO task_cache (kind, textbook_id, topic_title, payload)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(kind, textbook_id, topic_title)"
            " DO UPDATE SET payload = excluded.payload",
            (str(kind), int(textbook_id), key, text),
        )
        await db.commit()
