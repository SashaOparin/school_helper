"""Предметы ученика и отметки «есть учебник».

Список предметов собирается из расписания ученика и дополняется предметами,
которые он добавил вручную на экране «Предметы с учебниками».

Отметка хранится в subject_textbooks_enabled. Если строки для предмета нет,
предмет считается отмеченным (значение по умолчанию — enabled = 1): так новый
ученик сразу видит все предметы из расписания отмеченными и снимает галочки
с тех, по которым учебника нет.
"""

import aiosqlite

DEFAULT_ENABLED = 1


def normalize_subject(subject) -> str:
    """Убирает лишние пробелы и переводы строк из названия предмета."""
    return " ".join(str(subject or "").split())


def _subject_key(subject: str) -> str:
    """Ключ сравнения названий без учёта регистра."""
    return normalize_subject(subject).casefold()


async def _has_textbook(user_id: int, subject: str) -> bool:
    """Есть ли у ученика загруженный учебник по этому предмету."""
    key = _subject_key(subject)
    async with aiosqlite.connect("lead.db") as db:
        cursor = await db.execute(
            "SELECT subject FROM textbooks WHERE user_id = ?", (user_id,)
        )
        rows = await cursor.fetchall()
    return any(_subject_key(row[0]) == key for row in rows)


async def _enabled_rows(user_id: int) -> list[tuple[str, int]]:
    async with aiosqlite.connect("lead.db") as db:
        cursor = await db.execute(
            "SELECT subject, enabled FROM subject_textbooks_enabled WHERE user_id = ?",
            (user_id,),
        )
        rows = await cursor.fetchall()
    return [(row[0], row[1]) for row in rows]


async def get_subjects(user_id: int) -> list[str]:
    """Уникальные предметы: сначала из расписания, затем добавленные вручную."""
    async with aiosqlite.connect("lead.db") as db:
        cursor = await db.execute(
            """
            SELECT subject, MIN(id) AS first_id
            FROM schedule
            WHERE tg_id = ?
            GROUP BY subject
            ORDER BY first_id
            """,
            (user_id,),
        )
        schedule_rows = await cursor.fetchall()

        cursor = await db.execute(
            """
            SELECT subject, MIN(rowid) AS first_id
            FROM subject_textbooks_enabled
            WHERE user_id = ?
            GROUP BY subject
            ORDER BY first_id
            """,
            (user_id,),
        )
        manual_rows = await cursor.fetchall()

    subjects: list[str] = []
    seen: set[str] = set()
    for row in list(schedule_rows) + list(manual_rows):
        name = normalize_subject(row[0])
        if not name:
            continue
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        subjects.append(name)
    return subjects


async def get_enabled(user_id: int) -> list[str]:
    """Предметы, по которым отмечено наличие учебника."""
    subjects = await get_subjects(user_id)
    disabled = {
        _subject_key(subject)
        for subject, enabled in await _enabled_rows(user_id)
        if not enabled
    }
    return [subject for subject in subjects if _subject_key(subject) not in disabled]


async def is_enabled(user_id: int, subject: str) -> bool:
    """True, если предмет отмечен; отсутствие строки означает «отмечен»."""
    key = _subject_key(subject)
    for row_subject, enabled in await _enabled_rows(user_id):
        if _subject_key(row_subject) == key:
            return bool(enabled)
    return await _has_textbook(user_id, subject)


async def toggle(user_id: int, subject: str) -> bool:
    """Переключает отметку и возвращает новое состояние (True — включено)."""
    name = normalize_subject(subject)
    if not name:
        return False

    key = name.casefold()
    async with aiosqlite.connect("lead.db") as db:
        cursor = await db.execute(
            "SELECT subject, enabled FROM subject_textbooks_enabled WHERE user_id = ?",
            (user_id,),
        )
        rows = await cursor.fetchall()

        stored_subject = None
        current = await _has_textbook(user_id, name)
        for row_subject, enabled in rows:
            if _subject_key(row_subject) == key:
                stored_subject = row_subject
                current = bool(enabled)
                break

        new_state = not current
        if stored_subject is None:
            await db.execute(
                """
                INSERT INTO subject_textbooks_enabled (user_id, subject, enabled)
                VALUES (?, ?, ?)
                """,
                (user_id, name, int(new_state)),
            )
        else:
            await db.execute(
                """
                UPDATE subject_textbooks_enabled
                SET enabled = ?
                WHERE user_id = ? AND subject = ?
                """,
                (int(new_state), user_id, stored_subject),
            )
        await db.commit()
    return new_state


async def add_subject(user_id: int, subject: str) -> bool:
    """Добавляет предмет вручную. False — такой предмет уже есть."""
    name = normalize_subject(subject)
    if not name:
        return False

    key = name.casefold()
    existing = {item.casefold() for item in await get_subjects(user_id)}
    if key in existing:
        return False

    async with aiosqlite.connect("lead.db") as db:
        await db.execute(
            """
            INSERT OR IGNORE INTO subject_textbooks_enabled (user_id, subject, enabled)
            VALUES (?, ?, ?)
            """,
            (user_id, name, DEFAULT_ENABLED),
        )
        await db.commit()
    return True
