import aiosqlite


async def create_tables(app):
    conn = await aiosqlite.connect("lead.db")
    await conn.execute("""CREATE TABLE IF NOT EXISTS users(
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            id_tg INTEGER UNIQUE, 
                            username TEXT NULL, 
                            class INTEGER NULL,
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
                        description TEXT DEFAULT '', -- Домашнее задание (текст),
                        FOREIGN KEY (tg_id) REFERENCES users(id_tg) ON DELETE CASCADE) """)

    schedule_columns = await conn.execute("PRAGMA table_info(schedule)")
    schedule_columns = await schedule_columns.fetchall()
    if "description" not in {column[1] for column in schedule_columns}:
        await conn.execute(
            "ALTER TABLE schedule ADD COLUMN description TEXT DEFAULT ''"
        )

    
    


    await conn.commit()
    await conn.close()



    