import aiosqlite


async def create_user(monday: str, tuesday: str, wednesday: str, thursday: str, friday: str, saturday: str, sunday: str):
    conn = await aiosqlite.connect("lead.db")
    await conn.execute(
        "INSERT INTO users (monday, tuesday, wednesday, thursday, friday, saturday, sunday) VALUES (?, ?, ?, ?, ?, ?, ?)", (monday, tuesday, wednesday, thursday, friday, saturday, sunday)
    )
    await conn.commit()
    await conn.close()
    