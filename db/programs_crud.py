"""Учебные программы, членства и приглашения в SQLite."""

from __future__ import annotations

import secrets

import aiosqlite


DB_PATH = "lead.db"
PROGRAM_STATUSES = {"draft", "active", "archived"}


async def create_program(
    name: str,
    grade: int | None = None,
    school_name: str | None = None,
    source: str = "school_plan",
) -> int:
    """Создать программу в статусе draft и вернуть её идентификатор."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            INSERT INTO programs (name, grade, school_name, source)
            VALUES (?, ?, ?, ?)
            """,
            (name, grade, school_name, source),
        )
        await db.commit()
        return int(cursor.lastrowid)


async def set_program_status(program_id: int, status: str) -> bool:
    """Перевести программу в один из разрешённых статусов."""
    if status not in PROGRAM_STATUSES:
        raise ValueError(f"Неизвестный статус программы: {status}")
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            UPDATE programs
            SET status = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (status, program_id),
        )
        await db.commit()
        return cursor.rowcount > 0


async def add_program_item(
    program_id: int,
    subject: str,
    textbook_id: int | None = None,
    title: str | None = None,
    author: str | None = None,
    publisher: str | None = None,
    year: int | None = None,
    required: int = 1,
    position: int = 0,
) -> int:
    """Добавить или обновить пункт, не создавая дубль по естественному ключу."""
    async with aiosqlite.connect(DB_PATH) as db:
        if title is None:
            cursor = await db.execute(
                """
                SELECT id FROM program_items
                WHERE program_id = ? AND subject = ? AND title IS NULL
                """,
                (program_id, subject),
            )
            row = await cursor.fetchone()
            if row:
                await db.execute(
                    """
                    UPDATE program_items
                    SET textbook_id = ?, author = ?, publisher = ?, year = ?,
                        required = ?, position = ?
                    WHERE id = ?
                    """,
                    (
                        textbook_id,
                        author,
                        publisher,
                        year,
                        required,
                        position,
                        row[0],
                    ),
                )
                await db.commit()
                return int(row[0])

        await db.execute(
            """
            INSERT INTO program_items (
                program_id, subject, textbook_id, title, author, publisher,
                year, required, position
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(program_id, subject, title) DO UPDATE SET
                textbook_id = excluded.textbook_id,
                author = excluded.author,
                publisher = excluded.publisher,
                year = excluded.year,
                required = excluded.required,
                position = excluded.position
            """,
            (
                program_id,
                subject,
                textbook_id,
                title,
                author,
                publisher,
                year,
                required,
                position,
            ),
        )
        cursor = await db.execute(
            """
            SELECT id FROM program_items
            WHERE program_id = ? AND subject = ? AND title IS ?
            """,
            (program_id, subject, title),
        )
        row = await cursor.fetchone()
        await db.commit()
        return int(row[0])


async def assign_textbook_to_program(
    program_id: int,
    textbook_id: int,
    required: int = 1,
    position: int = 0,
) -> int:
    """Связать учебник с программой, повторная связь обновляет тот же пункт."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            SELECT subject, title, author, publisher, year
            FROM textbooks WHERE id = ?
            """,
            (textbook_id,),
        )
        row = await cursor.fetchone()
    if row is None:
        raise ValueError(f"Учебник не найден: {textbook_id}")
    subject, title, author, publisher, year = row
    return await add_program_item(
        program_id,
        subject,
        textbook_id=textbook_id,
        title=title,
        author=author,
        publisher=publisher,
        year=year,
        required=required,
        position=position,
    )


async def create_invite(program_id: int, created_by_user_id: int | None = None) -> str:
    """Создать уникальный активный код; коллизия вызывает новую генерацию."""
    async with aiosqlite.connect(DB_PATH) as db:
        for _ in range(10):
            code = secrets.token_urlsafe(6)
            try:
                await db.execute(
                    """
                    INSERT INTO program_invites (
                        program_id, code, created_by_user_id
                    ) VALUES (?, ?, ?)
                    """,
                    (program_id, code, created_by_user_id),
                )
            except aiosqlite.IntegrityError:
                await db.rollback()
                continue
            await db.commit()
            return code
    raise RuntimeError("Не удалось создать уникальный код приглашения")


async def find_active_invite(code: str) -> dict | None:
    """Найти активное приглашение по коду."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM program_invites WHERE code = ? AND state = 'active'",
            (code,),
        )
        row = await cursor.fetchone()
    return dict(row) if row else None


async def revoke_invite(code: str) -> bool:
    """Отозвать активное приглашение; повторный отзыв возвращает False."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            UPDATE program_invites
            SET state = 'revoked', revoked_at = CURRENT_TIMESTAMP
            WHERE code = ? AND state = 'active'
            """,
            (code,),
        )
        await db.commit()
        return cursor.rowcount > 0


async def add_membership(
    user_id: int,
    program_id: int,
    grant_source: str = "admin_free",
    granted_by_user_id: int | None = None,
    invite_id: int | None = None,
) -> dict:
    """Создать активное членство или вернуть существующее без дубля."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute(
            """
            INSERT INTO program_memberships (
                user_id, program_id, grant_source, granted_by_user_id, invite_id
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id, program_id) DO NOTHING
            """,
            (user_id, program_id, grant_source, granted_by_user_id, invite_id),
        )
        cursor = await db.execute(
            """
            SELECT * FROM program_memberships
            WHERE user_id = ? AND program_id = ?
            """,
            (user_id, program_id),
        )
        row = await cursor.fetchone()
        if row["state"] != "active":
            await db.execute(
                """
                UPDATE program_memberships
                SET state = 'active', grant_source = ?,
                    granted_by_user_id = ?, invite_id = ?, revoked_at = NULL
                WHERE id = ?
                """,
                (grant_source, granted_by_user_id, invite_id, row["id"]),
            )
            cursor = await db.execute(
                "SELECT * FROM program_memberships WHERE id = ?", (row["id"],)
            )
            row = await cursor.fetchone()
        await db.commit()
        return dict(row)


async def revoke_membership(user_id: int, program_id: int) -> bool:
    """Отозвать активное членство и сбросить выбранную программу."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            UPDATE program_memberships
            SET state = 'revoked', revoked_at = CURRENT_TIMESTAMP
            WHERE user_id = ? AND program_id = ? AND state = 'active'
            """,
            (user_id, program_id),
        )
        revoked = cursor.rowcount > 0
        if revoked:
            await db.execute(
                """
                UPDATE users SET current_program_id = NULL
                WHERE id_tg = ? AND current_program_id = ?
                """,
                (user_id, program_id),
            )
        await db.commit()
        return revoked


async def join_by_invite(user_id: int, code: str) -> dict | None:
    """Добавить ученика в программу по активному коду."""
    invite = await find_active_invite(code)
    if invite is None:
        return None
    membership = await add_membership(
        user_id,
        int(invite["program_id"]),
        grant_source="invite",
        granted_by_user_id=invite["created_by_user_id"],
        invite_id=int(invite["id"]),
    )
    await set_current_program(user_id, int(invite["program_id"]))
    return membership


async def list_user_programs(user_id: int) -> list[dict]:
    """Вернуть программы с активным членством пользователя."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """
            SELECT p.*, m.id AS membership_id, m.grant_source, m.invite_id
            FROM programs AS p
            JOIN program_memberships AS m ON m.program_id = p.id
            WHERE m.user_id = ? AND m.state = 'active'
            ORDER BY p.id
            """,
            (user_id,),
        )
        rows = await cursor.fetchall()
    return [dict(row) for row in rows]


async def set_current_program(user_id: int, program_id: int) -> bool:
    """Выбрать текущую программу только при активном членстве."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            UPDATE users SET current_program_id = ?
            WHERE id_tg = ? AND EXISTS (
                SELECT 1 FROM program_memberships
                WHERE user_id = ? AND program_id = ? AND state = 'active'
            )
            """,
            (program_id, user_id, user_id, program_id),
        )
        await db.commit()
        return cursor.rowcount > 0


async def get_current_program(user_id: int) -> dict | None:
    """Вернуть текущую программу, если членство всё ещё активно."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """
            SELECT p.*
            FROM users AS u
            JOIN programs AS p ON p.id = u.current_program_id
            JOIN program_memberships AS m
                ON m.program_id = p.id AND m.user_id = u.id_tg
            WHERE u.id_tg = ? AND m.state = 'active'
            """,
            (user_id,),
        )
        row = await cursor.fetchone()
    return dict(row) if row else None
