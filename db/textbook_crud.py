"""Учебники, их оглавления и прогресс ученика в SQLite."""

from __future__ import annotations

from typing import Any

import aiosqlite

DB_PATH = "lead.db"

# Статусы распознавания PDF: текст готов / идёт OCR / распознать не удалось.
STATUS_READY = "ready"
STATUS_PROCESSING = "processing"
STATUS_ERROR = "error"
STATUSES = (STATUS_READY, STATUS_PROCESSING, STATUS_ERROR)


class TopicProgressRow(dict[str, Any]):
    """Строка темы с новым ``textbook_id`` и прежним набором итерируемых полей."""

    def __iter__(self):
        return (key for key in super().__iter__() if key != "textbook_id")


_TEXTBOOK_FIELDS = (
    "id, user_id, subject, author, title, publisher, year, "
    "found_online, source_url, local_path, status, created_at"
)
_ACCESSIBLE_TEXTBOOK_FIELDS = (
    "id, user_id, owner_user_id, subject, author, title, publisher, year, "
    "found_online, source_url, local_path, status, created_at"
)


async def ensure_tables() -> None:
    """Создать таблицы учебников, не изменяя общий модуль базы данных."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await db.executescript(
            """
            CREATE TABLE IF NOT EXISTS textbooks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                subject TEXT NOT NULL,
                author TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                publisher TEXT NOT NULL DEFAULT '',
                year INTEGER,
                found_online INTEGER NOT NULL DEFAULT 0,
                source_url TEXT NOT NULL DEFAULT '',
                local_path TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'ready',
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS topics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                textbook_id INTEGER NOT NULL,
                position INTEGER NOT NULL,
                title TEXT NOT NULL,
                UNIQUE(textbook_id, position),
                FOREIGN KEY (textbook_id) REFERENCES textbooks(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS topic_progress (
                user_id INTEGER NOT NULL,
                topic_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(user_id, topic_id),
                FOREIGN KEY (topic_id) REFERENCES topics(id) ON DELETE CASCADE
            );
            """
        )
        cursor = await db.execute("PRAGMA table_info(textbooks)")
        columns = {row[1] for row in await cursor.fetchall()}
        if "local_path" not in columns:
            await db.execute(
                "ALTER TABLE textbooks "
                "ADD COLUMN local_path TEXT NOT NULL DEFAULT ''"
            )
        if "status" not in columns:
            await db.execute(
                "ALTER TABLE textbooks "
                "ADD COLUMN status TEXT NOT NULL DEFAULT 'ready'"
            )
        if "owner_user_id" not in columns:
            await db.execute("ALTER TABLE textbooks ADD COLUMN owner_user_id INTEGER")
        await db.execute(
            "UPDATE textbooks SET owner_user_id = user_id "
            "WHERE owner_user_id IS NULL"
        )
        await db.commit()


async def add_textbook(user_id: int, meta: dict[str, Any]) -> int:
    """Добавить учебник ученика и вернуть его идентификатор."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            INSERT INTO textbooks (
                user_id, owner_user_id, subject, author, title, publisher, year,
                found_online, source_url, local_path, status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                user_id,
                meta.get("subject", ""),
                meta.get("author", ""),
                meta.get("title", ""),
                meta.get("publisher", ""),
                meta.get("year"),
                int(bool(meta.get("found_online", False))),
                meta.get("source_url", ""),
                meta.get("local_path", ""),
                meta.get("status", STATUS_READY),
            ),
        )
        await db.commit()
        return int(cursor.lastrowid)


async def get_textbooks(user_id: int) -> list[dict[str, Any]]:
    """Вернуть только учебники указанного ученика в порядке добавления."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"""
            SELECT {_TEXTBOOK_FIELDS}
            FROM textbooks
            WHERE user_id = ?
            ORDER BY id
            """,
            (user_id,),
        )
        rows = await cursor.fetchall()
    return [dict(row) for row in rows]


async def can_access_textbook(user_id: int, textbook_id: int) -> bool:
    """Доступ владельцу либо участнику программы с активным членством."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            SELECT 1 FROM textbooks AS b
            WHERE b.id = ? AND (
                b.owner_user_id = ? OR EXISTS (
                    SELECT 1
                    FROM program_items AS pi
                    JOIN program_memberships AS pm ON pm.program_id = pi.program_id
                    WHERE pi.textbook_id = b.id
                      AND pm.user_id = ? AND pm.state = 'active'
                )
            )
            """,
            (textbook_id, user_id, user_id),
        )
        return await cursor.fetchone() is not None


async def accessible_textbook_ids(user_id: int) -> list[int]:
    """Идентификаторы личных и доступных по активным членствам учебников."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            SELECT b.id FROM textbooks AS b
            WHERE b.owner_user_id = ? OR EXISTS (
                SELECT 1
                FROM program_items AS pi
                JOIN program_memberships AS pm ON pm.program_id = pi.program_id
                WHERE pi.textbook_id = b.id
                  AND pm.user_id = ? AND pm.state = 'active'
            )
            ORDER BY b.id
            """,
            (user_id, user_id),
        )
        rows = await cursor.fetchall()
    return [int(row[0]) for row in rows]


async def get_accessible_textbooks(user_id: int) -> list[dict[str, Any]]:
    """Личные и программные учебники без дублей, в порядке добавления."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"""
            SELECT {_ACCESSIBLE_TEXTBOOK_FIELDS}
            FROM textbooks AS b
            WHERE b.owner_user_id = ? OR EXISTS (
                SELECT 1
                FROM program_items AS pi
                JOIN program_memberships AS pm ON pm.program_id = pi.program_id
                WHERE pi.textbook_id = b.id
                  AND pm.user_id = ? AND pm.state = 'active'
            )
            ORDER BY b.id
            """,
            (user_id, user_id),
        )
        rows = await cursor.fetchall()
    return [dict(row) for row in rows]


async def get_textbook_by_subject(
    user_id: int, subject: str
) -> dict[str, Any] | None:
    """Найти первый учебник ученика по точному названию предмета."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"""
            SELECT {_TEXTBOOK_FIELDS}
            FROM textbooks
            WHERE user_id = ? AND subject = ?
            ORDER BY id
            LIMIT 1
            """,
            (user_id, subject),
        )
        row = await cursor.fetchone()
    return dict(row) if row is not None else None


async def get_textbook(user_id: int, textbook_id: int) -> dict[str, Any] | None:
    """Вернуть учебник, только если он принадлежит указанному ученику."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"""
            SELECT {_TEXTBOOK_FIELDS}
            FROM textbooks
            WHERE id = ? AND user_id = ?
            """,
            (textbook_id, user_id),
        )
        row = await cursor.fetchone()
    return dict(row) if row is not None else None


async def set_textbook_path(textbook_id: int, local_path: str) -> None:
    """Связать учебник с локально сохранённым PDF."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE textbooks SET local_path = ? WHERE id = ?",
            (local_path, textbook_id),
        )
        await db.commit()


async def set_online_source(user_id: int, textbook_id: int, source_url: str) -> None:
    """Сохранить официальный источник загруженного PDF."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            UPDATE textbooks SET found_online = 1, source_url = ?
            WHERE id = ? AND user_id = ?
            """,
            (source_url, textbook_id, user_id),
        )
        await db.commit()


async def set_status(textbook_id: int, status: str) -> bool:
    """Записать статус распознавания учебника; True, если строка обновлена."""
    if status not in STATUSES:
        raise ValueError(f"Неизвестный статус учебника: {status}")
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "UPDATE textbooks SET status = ? WHERE id = ?",
            (status, textbook_id),
        )
        await db.commit()
        return cursor.rowcount > 0


async def delete_textbook(user_id: int, textbook_id: int) -> bool:
    """Удалить учебник ученика вместе с темами и прогрессом по ним.

    Чужой учебник не удаляется: False и данные остаются нетронутыми.
    Прогресс удаляется явно, не полагаясь только на ON DELETE CASCADE.
    """
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        cursor = await db.execute(
            "SELECT id FROM textbooks WHERE id = ? AND user_id = ?",
            (textbook_id, user_id),
        )
        if await cursor.fetchone() is None:
            return False

        await db.execute(
            """
            DELETE FROM topic_progress
            WHERE topic_id IN (SELECT id FROM topics WHERE textbook_id = ?)
            """,
            (textbook_id,),
        )
        await db.execute("DELETE FROM topics WHERE textbook_id = ?", (textbook_id,))
        cursor = await db.execute(
            "DELETE FROM textbooks WHERE id = ? AND user_id = ?",
            (textbook_id, user_id),
        )
        await db.commit()
        return cursor.rowcount > 0


async def add_topics(textbook_id: int, titles: list[str]) -> None:
    """Сохранить темы в исходном порядке; позиции нумеруются с нуля."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await db.executemany(
            """
            INSERT INTO topics (textbook_id, position, title)
            VALUES (?, ?, ?)
            """,
            [
                (textbook_id, position, title)
                for position, title in enumerate(titles)
            ],
        )
        await db.commit()


async def append_topics(textbook_id: int, titles: list[str]) -> int:
    """Дописать новые пункты оглавления, сохраняя порядок и прогресс."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute(
            "SELECT position, title FROM topics WHERE textbook_id = ? ORDER BY position",
            (textbook_id,),
        )
        existing = await cursor.fetchall()
        seen = {" ".join(title.split()).casefold() for _, title in existing}
        position = existing[-1][0] + 1 if existing else 0
        new_topics = []
        for title in titles:
            cleaned = " ".join(title.split())
            key = cleaned.casefold()
            if key and key not in seen:
                new_topics.append((textbook_id, position, cleaned))
                position += 1
                seen.add(key)
        await db.executemany(
            "INSERT INTO topics (textbook_id, position, title) VALUES (?, ?, ?)",
            new_topics,
        )
        await db.commit()
    return len(existing) + len(new_topics)


async def get_topics(textbook_id: int) -> list[dict[str, Any]]:
    """Вернуть темы учебника по возрастанию position."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """
            SELECT id, textbook_id, position, title
            FROM topics
            WHERE textbook_id = ?
            ORDER BY position
            """,
            (textbook_id,),
        )
        rows = await cursor.fetchall()
    return [dict(row) for row in rows]


async def get_topics_with_progress(
    user_id: int, textbook_id: int
) -> list[dict[str, Any]]:
    """Вернуть темы учебника ученика с признаком прохождения."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """
            SELECT t.id, t.textbook_id, t.title,
                   CASE WHEN p.status = 'done' THEN 1 ELSE 0 END AS done
            FROM topics AS t
            JOIN textbooks AS b ON b.id = t.textbook_id
            LEFT JOIN topic_progress AS p
                ON p.topic_id = t.id AND p.user_id = ?
            WHERE t.textbook_id = ? AND b.user_id = ?
            ORDER BY t.position
            """,
            (user_id, textbook_id, user_id),
        )
        rows = await cursor.fetchall()
    return [
        TopicProgressRow(
            id=int(row["id"]),
            textbook_id=int(row["textbook_id"]),
            title=str(row["title"]),
            done=bool(row["done"]),
        )
        for row in rows
    ]


async def set_topic_status(user_id: int, topic_id: int, done: bool) -> bool:
    """Записать done/planned только для темы учебника этого ученика."""
    status = "done" if done else "planned"
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        cursor = await db.execute(
            """
            INSERT INTO topic_progress (user_id, topic_id, status, updated_at)
            SELECT ?, t.id, ?, CURRENT_TIMESTAMP
            FROM topics AS t
            JOIN textbooks AS b ON b.id = t.textbook_id
            WHERE t.id = ? AND b.user_id = ?
            ON CONFLICT(user_id, topic_id) DO UPDATE SET
                status = excluded.status,
                updated_at = CURRENT_TIMESTAMP
            """,
            (user_id, status, topic_id, user_id),
        )
        await db.commit()
        return cursor.rowcount > 0


async def get_progress(user_id: int, textbook_id: int) -> dict[int, str]:
    """Вернуть статусы тем, если учебник принадлежит ученику."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            SELECT p.topic_id, p.status
            FROM topic_progress AS p
            JOIN topics AS t ON t.id = p.topic_id
            JOIN textbooks AS b ON b.id = t.textbook_id
            WHERE p.user_id = ? AND t.textbook_id = ? AND b.user_id = ?
            ORDER BY t.position
            """,
            (user_id, textbook_id, user_id),
        )
        rows = await cursor.fetchall()
    return {int(topic_id): str(status) for topic_id, status in rows}
