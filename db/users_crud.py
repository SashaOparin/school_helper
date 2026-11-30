import aiosqlite


DB_PATH = "lead.db"
FIRST_NAME_LIMIT = 40


def normalize_first_name(name) -> str:
    """Привести имя к виду для хранения: без лишних пробелов, до 40 символов."""
    if not isinstance(name, str):
        return ""
    return " ".join(name.split())[:FIRST_NAME_LIMIT].strip()


async def ensure_user(id_tg: int, username: str = None):
    """Создать пользователя с обычной ролью или вернуть существующего."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO users (id_tg, username) VALUES (?, ?)",
            (id_tg, username),
        )
        await db.commit()
    return await get_user(id_tg)


async def create_user(id_tg: int, username: str = None):
    return await ensure_user(id_tg, username)


async def get_user_role(id_tg: int):
    """Вернуть роль пользователя; административные права ей не задаются."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT role FROM users WHERE id_tg = ?", (id_tg,))
        row = await cursor.fetchone()
    return row[0] if row else None


async def get_user(id_tg: int):
    async with  aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM users WHERE id_tg = ?", (id_tg,))
        user = await cursor.fetchone()
        if user:
            data = dict(user)
            # Старые строки и NULL читаются как пустое имя, а не «None».
            data["first_name"] = normalize_first_name(data.get("first_name"))
            return data


async def set_first_name(id_tg: int, name) -> bool:
    """Сохранить имя ученика; пустое имя не перезаписывает сохранённое."""
    first_name = normalize_first_name(name)
    if not first_name:
        return False
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "UPDATE users SET first_name = ? WHERE id_tg = ?", (first_name, id_tg)
        )
        await db.commit()
        return cursor.rowcount > 0


async def get_first_name(id_tg: int) -> str:
    """Вернуть сохранённое имя или пустую строку, если имени ещё нет."""
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            cursor = await db.execute(
                "SELECT first_name FROM users WHERE id_tg = ?", (id_tg,)
            )
            row = await cursor.fetchone()
    except (aiosqlite.Error, OSError):
        # Экран не должен падать из-за отсутствия колонки или базы.
        return ""
    return normalize_first_name(row[0]) if row else ""


async def update_user(id_tg: int, class_num: int):
    async with  aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET class = ? WHERE id_tg = ?", (class_num, id_tg))
        await db.commit()
        return True


async def mark_onboarding_done(id_tg: int):
    """Отмечает, что ученик прошёл онбординг после ввода класса."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET onboarding_done = 1 WHERE id_tg = ?", (id_tg,)
        )
        await db.commit()
        return True


async def is_onboarding_done(id_tg: int) -> bool:
    """True, если ученик уже прошёл онбординг."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT onboarding_done FROM users WHERE id_tg = ?", (id_tg,)
        )
        row = await cursor.fetchone()
        return bool(row and row[0])
