import aiosqlite


async def add_school_subject(
    number_subject: int,
    subject: str,
    day: str,
    start_time: str,
    end_time: str,
    tg_id: int,
    homework: str = "",
):
    async with aiosqlite.connect("lead.db") as conn:
        await conn.execute(
            # Исправлено: предметы расписания хранятся в таблице schedule, а не users.
            "INSERT INTO schedule (number_subject, tg_id, subject, day, start_time, end_time, description) VALUES (?,?,?,?,?,?,?)",
            (number_subject, tg_id, subject, day, start_time, end_time, homework),
        )
        await conn.commit()


def _schedule_key(
    day,
    subject,
    start_time,
    end_time,
    number_subject,
    room,
) -> tuple:
    """Ключ урока для проверки дублей.

    Регистр названия предмета сравнивается без учёта: SQLite ``lower()``
    понимает только латиницу, поэтому кириллицу приводит к нижнему регистру
    Python. Пустые ``end_time``/``room`` равны и NULL, и пустой строке.
    """
    try:
        number = int(number_subject)
    except (TypeError, ValueError):
        number = 0
    return (
        str(day or "").strip().casefold(),
        number,
        str(subject or "").strip().casefold(),
        str(start_time or "").strip(),
        str(end_time or "").strip(),
        str(room or "").strip(),
    )


async def _existing_schedule_keys(conn, tg_id: int) -> set[tuple]:
    """Собрать ключи уже сохранённых уроков ученика, включая архивные.

    Архивная строка тоже считается существующей: повторная загрузка того же
    фото не создаёт рядом активный дубль, вернуть урок можно кнопкой
    «Вернуть в расписание».
    """
    cursor = await conn.execute(
        "SELECT day, subject, start_time, end_time, number_subject, room "
        "FROM schedule WHERE tg_id = ?",
        (tg_id,),
    )
    rows = await cursor.fetchall()
    return {
        _schedule_key(day, subject, start_time, end_time, number_subject, room)
        for day, subject, start_time, end_time, number_subject, room in rows
    }


async def add_schedule_items(schedule_items: list[dict], tg_id: int) -> int:
    """Добавить проверенный пакет предметов одной транзакцией.

    Урок, который уже есть у ученика (тот же день, номер, предмет без учёта
    регистра, время и кабинет), пропускается — повторная загрузка того же
    фото не плодит дубли. Возвращает число реально добавленных строк.
    """
    async with aiosqlite.connect("lead.db") as conn:
        seen = await _existing_schedule_keys(conn, tg_id)
        values = []
        for item in schedule_items:
            key = _schedule_key(
                item["day"],
                item["subject"],
                item["start_time"],
                item["end_time"],
                item["number_subject"],
                item.get("room") or "",
            )
            # Ключ попадает в seen сразу: дубли внутри одного пакета тоже
            # отсекаются, не дожидаясь видимости ещё не закоммиченной строки.
            if key in seen:
                continue
            seen.add(key)
            values.append(
                (
                    item["day"],
                    item["subject"],
                    item["start_time"],
                    item["end_time"],
                    item["number_subject"],
                    item.get("room") or "",
                    tg_id,
                )
            )
        if values:
            await conn.executemany(
                "INSERT INTO schedule "
                "(day, subject, start_time, end_time, number_subject, room, tg_id) "
                "VALUES (?,?,?,?,?,?,?)",
                values,
            )
            await conn.commit()
        return len(values)


async def get_schedule_items(tg_id, *, include_archived: bool = False):
    """Вернуть уроки ученика.

    По умолчанию архивные строки скрыты: экраны учёбы и меню работают
    только с активным расписанием. Экран расписания передаёт
    ``include_archived=True``, чтобы показать архив отдельным блоком.
    """
    query = "SELECT * FROM schedule WHERE tg_id = ?"
    if not include_archived:
        # COALESCE/NULLIF спасают старые строки без статуса и с пустым статусом.
        query += (
            " AND COALESCE(NULLIF(TRIM(status), ''), 'active') <> 'archived'"
        )
    async with aiosqlite.connect("lead.db") as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(query, (tg_id,))
        lessons = await cursor.fetchall()
        if lessons:
            lst = []
            for lesson in lessons:
                lst.append(dict(lesson))
            return lst
    return []


async def delete_schedule_items(tg_id: int):
    async with aiosqlite.connect("lead.db") as db:
        await db.execute("DELETE FROM schedule WHERE tg_id = ?", (tg_id,))
        await db.commit()


async def archive_schedule_item(tg_id: int, subject_id: int) -> bool:
    """Убрать урок из активного расписания, не удаляя строку.

    Строка остаётся в таблице со status='archived': номер урока и домашнее
    задание сохраняются, а вернуть урок можно через restore_schedule_item.
    """
    async with aiosqlite.connect("lead.db") as db:
        cursor = await db.execute(
            "UPDATE schedule SET status = 'archived' "
            "WHERE tg_id = ? AND id = ? "
            "AND COALESCE(NULLIF(TRIM(status), ''), 'active') <> 'archived'",
            (tg_id, subject_id),
        )
        await db.commit()
        return cursor.rowcount > 0


async def restore_schedule_item(tg_id: int, subject_id: int) -> bool:
    """Вернуть архивный урок в активное расписание."""
    async with aiosqlite.connect("lead.db") as db:
        cursor = await db.execute(
            "UPDATE schedule SET status = 'active' "
            "WHERE tg_id = ? AND id = ? "
            "AND COALESCE(NULLIF(TRIM(status), ''), 'active') = 'archived'",
            (tg_id, subject_id),
        )
        await db.commit()
        return cursor.rowcount > 0


async def delete_schedule_item(tg_id: int, subject_id: int) -> bool:
    """Совместимость: раньше строка удалялась, теперь уходит в архив."""
    return await archive_schedule_item(tg_id, subject_id)


async def get_schedule_item_by_id(tg_id: int, subject_id: int):
    async with aiosqlite.connect("lead.db") as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM schedule WHERE tg_id = ? AND id = ?",
            (tg_id, subject_id),
        )
        lesson = await cursor.fetchone()
        return dict(lesson) if lesson else None


async def update_subject_description(
    tg_id: int, subject_id: int, description: str
) -> bool:
    """Обновить описание только в строке, принадлежащей владельцу."""
    async with aiosqlite.connect("lead.db") as db:
        cursor = await db.execute(
            "UPDATE schedule SET description = ? WHERE id = ? AND tg_id = ?",
            (description, subject_id, tg_id),
        )
        await db.commit()
        return cursor.rowcount > 0


async def set_user_shift(tg_id: int, shift: int | None) -> bool:
    """Сохранить распознанную смену ученика."""
    async with aiosqlite.connect("lead.db") as db:
        cursor = await db.execute(
            "UPDATE users SET shift = ? WHERE id_tg = ?",
            (shift, tg_id),
        )
        await db.commit()
        return cursor.rowcount > 0


async def get_user_shift(tg_id: int) -> int | None:
    """Вернуть смену ученика или None, если она не задана."""
    async with aiosqlite.connect("lead.db") as db:
        cursor = await db.execute(
            "SELECT shift FROM users WHERE id_tg = ?",
            (tg_id,),
        )
        row = await cursor.fetchone()
        return row[0] if row is not None else None


async def update_subject_time(
    tg_id: int,
    subject_id: int,
    start_time: str,
    end_time: str,
) -> bool:
    async with aiosqlite.connect("lead.db") as db:
        cursor = await db.execute(
            """
            UPDATE schedule
            SET start_time = ?, end_time = ?
            WHERE tg_id = ? AND id = ?
            """,
            (start_time, end_time, tg_id, subject_id),
        )
        await db.commit()
        return cursor.rowcount > 0