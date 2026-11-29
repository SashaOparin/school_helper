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


async def add_schedule_items(schedule_items: list[dict], tg_id):
    """
    my_lessons = [ {"day": "monday", "subject": "Математика", "start_time": "09:00", "end_time": "09:45"},
    {"day": "monday", "subject": "Русский язык", "start_time": "10:00", "end_time": "10:45"},
    {"day": "tuesday", "subject": "История", "start_time": "09:00", "end_time": "09:45"}
    ]
    """
    async with aiosqlite.connect("lead.db") as conn:
        print("Adding schedule items to the database...")
        for item in schedule_items:
            await conn.execute(
                "INSERT INTO schedule (day, subject, start_time, end_time, number_subject, tg_id) VALUES (?,?,?,?,?,?)",
                (
                    item["day"],
                    item["subject"],
                    item["start_time"],
                    item["end_time"],
                    item["number_subject"],
                    tg_id,
                ),
            )
        await conn.commit()


async def get_schedule_items(tg_id):
    async with aiosqlite.connect("lead.db") as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM schedule WHERE tg_id = ?", (tg_id,))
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


async def delete_schedule_item(tg_id: int, subject_id: int) -> bool:
    async with aiosqlite.connect("lead.db") as db:
        cursor = await db.execute(
            "SELECT day FROM schedule WHERE tg_id = ? AND id = ?",
            (tg_id, subject_id),
        )
        subject = await cursor.fetchone()
        if subject is None:
            return False

        day = subject[0]
        await db.execute(
            "DELETE FROM schedule WHERE tg_id = ? AND id = ?",
            (tg_id, subject_id),
        )
        cursor = await db.execute(
            """
            SELECT id FROM schedule
            WHERE tg_id = ? AND day IS ?
            ORDER BY
                CASE WHEN number_subject IS NULL THEN 999 ELSE number_subject END,
                id
            """,
            (tg_id, day),
        )
        remaining_subjects = await cursor.fetchall()
        for number_subject, (remaining_id,) in enumerate(remaining_subjects, start=1):
            await db.execute(
                "UPDATE schedule SET number_subject = ? WHERE tg_id = ? AND id = ?",
                (number_subject, tg_id, remaining_id),
            )

        await db.commit()
        return True


async def get_schedule_item_by_id(tg_id: int, subject_id: int):
    async with aiosqlite.connect("lead.db") as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM schedule WHERE tg_id = ? AND id = ?",
            (tg_id, subject_id),
        )
        lesson = await cursor.fetchone()
        return dict(lesson) if lesson else None


async def update_subject_description(subject_id: int, description: str):
    async with aiosqlite.connect("lead.db") as db:
        await db.execute(
            "UPDATE schedule SET description = ? WHERE id = ?",
            (description, subject_id)
        )
        await db.commit()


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