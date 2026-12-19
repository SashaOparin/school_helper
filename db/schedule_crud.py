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


def _number_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _clean_room(value) -> str:
    return str(value or "").strip()


def _lesson_identity(row: dict) -> tuple:
    """Ключ урока по дню, началу и предмету (без кабинета и номера).

    Один и тот же урок может быть распознан сначала без кабинета или с
    ``number_subject=0``, а повторно — уже с полными данными: это один урок.
    """
    day = str(row.get("day") or "").strip().casefold()
    subject = " ".join(str(row.get("subject") or "").split()).casefold()
    start = str(row.get("start_time") or "").strip()
    if start:
        return ("t", day, start, subject)
    return ("n", day, _number_int(row.get("number_subject")), subject)


def _day_subject_key(row: dict) -> tuple:
    return (
        str(row.get("day") or "").strip().casefold(),
        " ".join(str(row.get("subject") or "").split()).casefold(),
    )


def _merge_into(existing: dict, incoming: dict) -> tuple:
    """Дополнить пустые поля существующей строки; вернуть новые значения и флаг."""
    room = _clean_room(existing.get("room")) or _clean_room(incoming.get("room"))
    end_time = str(existing.get("end_time") or "").strip() or str(incoming.get("end_time") or "").strip()
    number = _number_int(existing.get("number_subject")) or _number_int(incoming.get("number_subject"))
    changed = (
        room != _clean_room(existing.get("room"))
        or end_time != str(existing.get("end_time") or "").strip()
        or number != _number_int(existing.get("number_subject"))
    )
    return room, number, end_time, changed


async def add_schedule_items(schedule_items: list[dict], tg_id: int) -> int:
    """Добавить проверенный пакет предметов одной транзакцией без дублей уроков.

    Совпадение определяется по дню, времени начала и названию предмета: если
    урок уже есть, пустые в нём кабинет/номер/время окончания дописываются из
    нового распознавания, а вторая строка не вставляется. Возвращает число
    новых добавленных строк (дополненные существующие строки не считаются).
    """
    async with aiosqlite.connect("lead.db") as conn:
        cursor = await conn.execute(
            """
            SELECT id, day, subject, start_time, end_time, number_subject, room
            FROM schedule WHERE tg_id = ?
            """,
            (tg_id,),
        )
        existing_rows = [
            {
                "id": row[0],
                "day": row[1],
                "subject": row[2],
                "start_time": row[3],
                "end_time": row[4],
                "number_subject": row[5],
                "room": row[6],
            }
            for row in await cursor.fetchall()
        ]
        by_key = {_lesson_identity(row): row for row in existing_rows}
        by_day_subject: dict[tuple, list[dict]] = {}
        for row in existing_rows:
            by_day_subject.setdefault(_day_subject_key(row), []).append(row)
        original_fields = {
            row["id"]: (
                _clean_room(row.get("room")),
                _number_int(row.get("number_subject")),
                str(row.get("end_time") or "").strip(),
            )
            for row in existing_rows
        }

        added_values = []

        for item in schedule_items:
            candidate = dict(item)
            candidate.setdefault("room", "")
            candidate.setdefault("end_time", "")
            candidate.setdefault("number_subject", 0)

            target = by_key.get(_lesson_identity(candidate))
            if target is None and not str(candidate.get("start_time") or "").strip():
                same_subject = by_day_subject.get(_day_subject_key(candidate), [])
                if len(same_subject) == 1:
                    target = same_subject[0]

            if target is not None:
                room, number, end_time, changed = _merge_into(target, candidate)
                if changed:
                    target["room"] = room
                    target["number_subject"] = number
                    target["end_time"] = end_time
                continue

            values_row = (
                candidate["day"],
                candidate["subject"],
                candidate["start_time"],
                candidate["end_time"],
                candidate["number_subject"],
                _clean_room(candidate.get("room")),
                tg_id,
            )
            added_values.append(values_row)
            new_row = {
                "id": None,
                "day": values_row[0],
                "subject": values_row[1],
                "start_time": values_row[2],
                "end_time": values_row[3],
                "number_subject": values_row[4],
                "room": values_row[5],
            }
            by_key[_lesson_identity(new_row)] = new_row
            by_day_subject.setdefault(_day_subject_key(new_row), []).append(new_row)

        added_values = []
        for row in by_key.values():
            if row["id"] is None:
                added_values.append(
                    (
                        row["day"],
                        row["subject"],
                        row["start_time"],
                        row["end_time"],
                        row["number_subject"],
                        _clean_room(row.get("room")),
                        tg_id,
                    )
                )
        updated_rows = [
            (
                _clean_room(row.get("room")),
                _number_int(row.get("number_subject")),
                str(row.get("end_time") or "").strip(),
                row["id"],
                tg_id,
            )
            for row in by_key.values()
            if row["id"] is not None
            and (
                _clean_room(row.get("room")),
                _number_int(row.get("number_subject")),
                str(row.get("end_time") or "").strip(),
            )
            != original_fields[row["id"]]
        ]

        if updated_rows:
            await conn.executemany(
                """
                UPDATE schedule
                SET room = ?, number_subject = ?, end_time = ?
                WHERE id = ? AND tg_id = ?
                """,
                updated_rows,
            )
        if added_values:
            await conn.executemany(
                "INSERT INTO schedule "
                "(day, subject, start_time, end_time, number_subject, room, tg_id) "
                "VALUES (?,?,?,?,?,?,?)",
                added_values,
            )
        if updated_rows or added_values:
            await conn.commit()
        return len(added_values)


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