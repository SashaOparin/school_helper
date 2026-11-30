# Обновление бота: переход на OpenAI-ключ

Коммиты в репозитории: `fecebef` (провайдер, кнопки) и `ede9039` (после «Завершить» открывается расписание).

## 1. Обновить код

```powershell
cd C:\Users\aleks\programs\school_helper
git pull
```

Должен появиться коммит `fecebef`. Если git ругается на локальные изменения — сохрани их или отменить: `git stash`, потом `git pull`, потом `git stash pop`.

## 2. Доустановить зависимости (один раз)

```powershell
.\.venv\Scripts\python.exe -m pip install -r req.txt
```

## 3. Настроить .env

Открой файл:

```powershell
notepad .env
```

Приведи к виду (значения — свои, без кавычек):

```
TOKEN=<токен твоего бота от BotFather>
LLM_PROVIDER=openai
OPENAI_API_KEY=<романенковский ключ sk-proj-...>
MODEL_TEXT=gpt-5-mini
MODEL_VISION=gpt-5-mini
```

`KIMI_API_KEY` можно оставить пустым или удалить — при `LLM_PROVIDER=openai` он не используется.

## 4. Проверить настройки

```powershell
.\.venv\Scripts\python.exe -c "from dotenv import load_dotenv; load_dotenv(override=True); from config.settings import LLM_PROVIDER, MODEL_TEXT, MODEL_VISION; print(LLM_PROVIDER, MODEL_TEXT, MODEL_VISION)"
```

Ожидаемо:

```
openai gpt-5-mini gpt-5-mini
```

## 5. Перезапустить бота

Останови старый процесс (Ctrl+C в окне, где запущен `make look`), затем:

```powershell
make look
```

или:

```powershell
.\.venv\Scripts\python.exe main_tg.py
```

## 6. Проверить в Telegram

1. `/start` → меню открывается.
2. Отправить фото расписания → «Принял фото, распознаю…» → «+N уроков».
3. Нажать «Добавить урок вручную» → должен открыться выбор дня (раньше было «Кнопка устарела»).
4. Открыть предмет в расписании → в карточке должна быть кнопка «Назад» (возврат в расписание).

## Если что-то не так

Пришли последние строки из окна, где запущен бот, после проблемного действия. Там будет тип ошибки:
- `LLMError` с упоминанием `OPENAI_API_KEY` — ключ не подхватился (проверь `.env`, кавычки, папку);
- `Расписание: фото не распознано: ...` — модель ответила, но не JSON; нужен текст ошибки.

Ключ в репозиторий не коммитить, `.env` не отправлять в чат.
