import aiosqlite


DB_PATH = "lead.db"


async def create_tables(app):
    conn = await aiosqlite.connect(DB_PATH)
    await conn.execute("""CREATE TABLE IF NOT EXISTS users(
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            id_tg INTEGER UNIQUE, 
                            username TEXT NULL, 
                            class INTEGER NULL,
                            shift INTEGER NULL,
                            onboarding_done INTEGER DEFAULT 0,
                            first_name TEXT DEFAULT '',
                            role TEXT NOT NULL DEFAULT 'user',
                            current_program_id INTEGER,
                            created_at DATETIME DEFAULT CURRENT_TIMESTAMP)""")
    

    await conn.execute("""CREATE TABLE IF NOT EXISTS victorins(
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            topic TEXT, 
                            class INTEGER,
                            created_at DATETIME DEFAULT CURRENT_TIMESTAMP)""")
    
    await conn.execute("""CREATE TABLE IF NOT EXISTS questions(
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        question TEXT , 
                        vict_id INTEGER,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                       
                       FOREIGN KEY (vict_id) REFERENCES victorins(id) ON DELETE CASCADE)""")

    await conn.execute("""CREATE TABLE IF NOT EXISTS answers(
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        text TEXT , 
                        quest_id INTEGER,
                        correct INTEGER,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                       
                        FOREIGN KEY (quest_id) REFERENCES questions(id) ON DELETE CASCADE)""")  
    
    await conn.execute("""CREATE TABLE IF NOT EXISTS schedule(
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        subject TEXT, 
                        tg_id INTEGER, 
                        day TEXT,
                        number_subject INTEGER,
                        start_time TEXT,
                        end_time TEXT, 
                        room TEXT NOT NULL DEFAULT '',
                        description TEXT DEFAULT '', -- Домашнее задание (текст),
                        status TEXT NOT NULL DEFAULT 'active', -- active/archived
                        FOREIGN KEY (tg_id) REFERENCES users(id_tg) ON DELETE CASCADE) """)

    # Предметы, по которым у ученика есть учебник (отметки на экране «Предметы»).
    await conn.execute("""CREATE TABLE IF NOT EXISTS subject_textbooks_enabled(
                        user_id INTEGER,
                        subject TEXT,
                        enabled INTEGER DEFAULT 1,
                        PRIMARY KEY (user_id, subject))""")

    schedule_columns = await conn.execute("PRAGMA table_info(schedule)")
    schedule_columns = await schedule_columns.fetchall()
    schedule_column_names = {column[1] for column in schedule_columns}
    if "description" not in schedule_column_names:
        await conn.execute(
            "ALTER TABLE schedule ADD COLUMN description TEXT DEFAULT ''"
        )
    if "room" not in schedule_column_names:
        await conn.execute(
            "ALTER TABLE schedule ADD COLUMN room TEXT NOT NULL DEFAULT ''"
        )
    # Мягкое удаление: урок не стирается, а получает status='archived'.
    # Старые строки после ALTER становятся active — их видно как раньше.
    if "status" not in schedule_column_names:
        await conn.execute(
            "ALTER TABLE schedule ADD COLUMN status TEXT NOT NULL DEFAULT 'active'"
        )
    await conn.execute("UPDATE schedule SET room = '' WHERE room IS NULL")
    await conn.execute(
        "UPDATE schedule SET status = 'active' "
        "WHERE status IS NULL OR TRIM(status) = ''"
    )

    # Старые базы созданы без флага онбординга — добавляем колонку на месте.
    users_columns = await conn.execute("PRAGMA table_info(users)")
    users_columns = await users_columns.fetchall()
    users_column_names = {column[1] for column in users_columns}
    if "shift" not in users_column_names:
        await conn.execute("ALTER TABLE users ADD COLUMN shift INTEGER NULL")
    if "onboarding_done" not in users_column_names:
        await conn.execute(
            "ALTER TABLE users ADD COLUMN onboarding_done INTEGER DEFAULT 0"
        )
    # Старые базы не хранили имя — добавляем колонку, не трогая записи.
    if "first_name" not in users_column_names:
        await conn.execute(
            "ALTER TABLE users ADD COLUMN first_name TEXT DEFAULT ''"
        )
    await conn.execute("UPDATE users SET first_name = '' WHERE first_name IS NULL")
    if "role" not in users_column_names:
        await conn.execute(
            "ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'user'"
        )
    if "current_program_id" not in users_column_names:
        await conn.execute("ALTER TABLE users ADD COLUMN current_program_id INTEGER")

    await conn.executescript("""
        CREATE TABLE IF NOT EXISTS programs(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            grade INTEGER,
            school_name TEXT,
            source TEXT NOT NULL DEFAULT 'school_plan',
            status TEXT NOT NULL DEFAULT 'draft'
                CHECK(status IN ('draft', 'active', 'archived')),
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS program_items(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            program_id INTEGER NOT NULL REFERENCES programs(id) ON DELETE CASCADE,
            subject TEXT NOT NULL,
            textbook_id INTEGER REFERENCES textbooks(id),
            title TEXT,
            author TEXT,
            publisher TEXT,
            year INTEGER,
            required INTEGER NOT NULL DEFAULT 1,
            position INTEGER NOT NULL DEFAULT 0,
            UNIQUE(program_id, subject, title)
        );

        CREATE TABLE IF NOT EXISTS program_invites(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            program_id INTEGER REFERENCES programs(id),
            code TEXT NOT NULL UNIQUE,
            state TEXT NOT NULL DEFAULT 'active'
                CHECK(state IN ('active', 'revoked')),
            created_by_user_id INTEGER,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            revoked_at DATETIME
        );

        CREATE TABLE IF NOT EXISTS program_memberships(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            program_id INTEGER REFERENCES programs(id),
            state TEXT NOT NULL DEFAULT 'active'
                CHECK(state IN ('active', 'revoked')),
            grant_source TEXT NOT NULL DEFAULT 'admin_free',
            granted_by_user_id INTEGER,
            invite_id INTEGER REFERENCES program_invites(id),
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            revoked_at DATETIME,
            UNIQUE(user_id, program_id)
        );
    """)

    await conn.commit()

    
    

    await conn.close()

    # Таблицы учебников живут в отдельном модуле (T-15); создаём их при старте,
    # иначе первая же загрузка PDF упрётся в «no such table».
    from db.textbook_crud import ensure_tables

    await ensure_tables()

