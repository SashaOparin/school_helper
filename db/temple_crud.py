import aiosqlite


async def add_school_subject(
    number_subject: int,
    subject: str,
    day: str,
    start_time: str,
    end_time: str,
    tg_id: int,
):
    async with aiosqlite.connect("lead.db") as conn:
        await conn.execute(
            "INSERT INTO users (number_subject,tg_id, subject,day,start_time,end_time) VALUES (?,?,?,?,?,?)",
            (number_subject, tg_id, subject, day, start_time, end_time),
        )
        await conn.commit()


async def add_schedule_items(schedule_items: list[dict]):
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
                "INSERT INTO users (day, subject, start_time, end_time, number_subject, tg_id) VALUES (?,?,?,?,?,?)",
                (
                    item["day"],
                    item["subject"],
                    item["start_time"],
                    item["end_time"],
                    item["number_subject"],
                    item["tg_id"],
                ),
            )
        await conn.commit()
