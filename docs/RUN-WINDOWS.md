# Как запустить «Школьного помощника» на своём компьютере

Инструкция для Саши. Делай по шагам, ничего не пропускай. Все команды вводи в PowerShell.

## Что понадобится

- Windows 10 или 11 и интернет.
- 15 минут.
- Два секрета от папы: **токен бота** и **ключ API**. Их нельзя отправлять в чат, в GitHub и вообще никому.

## Шаг 1. Установить Python

1. Открой https://www.python.org/downloads/
2. Нажми жёлтую кнопку **Download Python 3.14.x**.
3. Запусти скачанный файл.
4. В первом окне установщика обязательно поставь галочку **Add python.exe to PATH**.
5. Нажми **Install Now** и дождись надписи **Setup was successful**. Закрой установщик.
6. Проверка: нажми **Пуск**, напиши `PowerShell`, нажми Enter. В чёрном окне введи:

```powershell
python --version
```

Должно появиться `Python 3.14.x`. Если написано «python не распознан» — переустанови Python и не забудь галочку **Add python.exe to PATH**.

## Шаг 2. Скачать программу

### Вариант А — если Git уже стоит

```powershell
cd C:\
git clone https://github.com/SashaOparin/school_helper.git
cd C:\school_helper
```

### Вариант Б — если Git не стоит

1. Открой https://github.com/SashaOparin/school_helper
2. Нажми зелёную кнопку **Code**, потом **Download ZIP**.
3. Распакуй архив в `C:\school_helper` (правой кнопкой → «Извлечь всё»). Папка должна называться именно `school_helper`.

Дальше все команды выполняй в папке программы:

```powershell
cd C:\school_helper
```

## Шаг 3. Установить библиотеки (один раз)

Введи по очереди:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r req.txt
```

Это займёт 2–5 минут. В окне будет много текста — это нормально. В конце не должно быть слова `ERROR`.

Проверка, что всё поставилось:

```powershell
.\.venv\Scripts\python.exe -c "import telegram, pymupdf, PIL; print('OK')"
```

Должно напечатать `OK`.

## Шаг 4. Создать файл с ключами

```powershell
Copy-Item .env.example .env
notepad .env
```

Откроется Блокнот. Заполни только две строки:

```
TOKEN=сюда_вставь_токен_бота
KIMI_API_KEY=сюда_вставь_ключ_API
```

Правила:

- без кавычек;
- без пробелов вокруг `=`;
- ничего не удаляй из файла, остальные строки оставь пустыми;
- сохрани через **Ctrl+S** и закрой Блокнот.

Если папа сказал, что ключ не Kimi, а OpenAI, — не вставляй его сам: он должен сказать, что ещё вписать в `KIMI_BASE_URL` и `MODEL_TEXT`.

## Шаг 5. Запустить бота

```powershell
cd C:\school_helper
.\.venv\Scripts\python.exe main_tg.py
```

Если всё хорошо, в окне появится строка:

```
Application started
```

Окно PowerShell не закрывай — пока оно открыто, бот работает.

## Шаг 6. Проверить в Telegram

1. Открой Telegram.
2. Найди бота, которого запускаешь (имя скажет папа).
3. Отправь ему `/start`.
4. Бот должен ответить меню.

Если ответил — всё работает.

## Как остановить

В окне PowerShell нажми **Ctrl+C**. Если спросит про завершение — ответь `Y` и Enter.

## Если не работает

| Что видишь | Что делать |
|---|---|
| `python : Имя "python" не распознано` | Python не установлен или без галочки PATH. Переустанови по шагу 1. |
| `No module named 'telegram'` | Команды запускаются не тем Python. Вводи именно `.\.venv\Scripts\python.exe ...` |
| `No module named 'pymupdf'` | Повтори шаг 3: `.\.venv\Scripts\python.exe -m pip install -r req.txt` |
| `Не задана обязательная переменная окружения KIMI_API_KEY` | Файл `.env` лежит не в `C:\school_helper` или называется `.env.txt`. Проверь командой `dir .env` и переименуй: `Rename-Item .env.txt .env` |
| `Invalid token` или `Unauthorized` | Неверный `TOKEN`. Скопируй токен ещё раз целиком, без пробелов. |
| `409 Conflict` | Этот же бот уже запущен на другом компьютере или в другом окне. Останови второй экземпляр. |
| `Application started`, но бот в Telegram молчит | Компьютер не пускает к Telegram. Включи VPN. Если папа настроил прокси — добавь в `.env` строку `BOT_PROXY=socks5://127.0.0.1:1080` и перезапусти. |
| `no such table` | Старая или битая база. Закрой бота, переименуй `lead.db` в `lead.db.old`, запусти снова — создастся новая база. Прогресс и учебники пропадут. |
| `ERROR: Could not find a version that satisfies...` | Скорее всего, установлен другой Python. Поставь 3.14 по шагу 1. |
| Ничего не понятно | Не удаляй папку. Скопируй последние 10 строк из PowerShell и пришли папе. |

## Где хранятся данные

- `lead.db` — база с расписанием и прогрессом (создаётся сама);
- `storage\books` — загруженные учебники;
- `logs\` — логи.

Эти файлы не попадают в GitHub. Удалять их нельзя — иначе пропадёт прогресс и учебники.

## Как обновить программу

Если ставил через Git:

```powershell
cd C:\school_helper
git pull
.\.venv\Scripts\python.exe -m pip install -r req.txt
```

Потом запусти бота заново. `lead.db` и `storage` не удаляй.

## Нельзя

- запускать один и тот же токен на двух компьютерах одновременно;
- отправлять файл `.env` в чат или в GitHub;
- коммитить `lead.db`, папку `storage` и папку `logs`.
