"""
Голосовые сообщения: распознавание речи отключено.

У провайдера Kimi нет распознавания аудио, поэтому без отдельно настроенной
модели STT (MODEL_STT) транскрипция недоступна.
"""
import logging
from pathlib import Path
import tempfile
from telegram import Update
from telegram.ext import ContextTypes

from config.settings import MODEL_STT
from services import llm
from services.llm import LLMError

logger = logging.getLogger(__name__)

# Провайдер (Kimi) не принимает аудио, поэтому без явно заданной модели STT
# распознавание выключено.
STT_UNAVAILABLE = "Распознавание речи не настроено"

 
async def transcribe_voice(voice_path: Path) -> str:
    """Переводит голосовое в текст. voice_path — путь к ogg/м4а файлу."""
    if not MODEL_STT:
        raise LLMError(STT_UNAVAILABLE)
    # Отдельного STT-провайдера в проекте нет: Kimi распознавание аудио не умеет.
    raise LLMError(STT_UNAVAILABLE)

async def check_answer(question, answer) -> str:
    """Проверяет ответ ученика и возвращает 'Правильно' или 'Неправильно'."""
    answer_text = await llm.ask(
        system=(
            "Ты ассистент школьника, ты должен проверить ответ ученика на вопрос и сказать правильно он ответил или нет. "
            "Ответ должен быть в формате: 'Правильно' или 'Неправильно'.В ОТВЕТЕ НЕ БОЛЬШЕ ЧЕМ 1024 СИМВОЛОВ ПИШИ."
        ),
        user=f"Вопрос: {question}\nОтвет ученика: {answer}",
        max_tokens=900,
    )
    return answer_text

async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Голосовое сообщение — транскрибируем, парсим, сохраняем."""

    user_id = update.effective_user.id
    voice = update.message.voice
    if not voice:
        return

    # Без модели STT не скачиваем файл: распознавание недоступно.
    if not MODEL_STT:
        await update.message.reply_text("Голосовые сообщения временно недоступны.")
        return

    if voice.duration > 120 or (voice.file_size or 0) > 5_000_000:
        await update.message.reply_text("Голосовое: до 2 минут и 5 МБ.")
        return

    await update.message.reply_text("Обрабатываю...")
    try:
        file = await context.bot.get_file(voice.file_id)
        with tempfile.TemporaryDirectory() as directory:
            tmp_path = Path(directory) / "voice.ogg"
            await file.download_to_drive(custom_path=tmp_path)
            text = await transcribe_voice(tmp_path)

        if not text.strip():
            await update.message.reply_text("Не смог разобрать голос. Попробуй ещё раз.")
            return

        await update.message.reply_text(f"Распознал: {text}")
    except Exception as e:
        logger.warning("Voice handling failed: %s", type(e).__name__)
        await update.message.reply_text(
            "Не удалось обработать голос. Попробуй позже."
        )