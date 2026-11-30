from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes
from telegram.error import Forbidden
from datetime import timedelta

async def reminder(context: ContextTypes.DEFAULT_TYPE):
    #отправляем
    try:
        await context.bot.send_message(context.job.user_id, "Привет")
    except Forbidden:
        #бот заблокирован — снимаем daily-задание, новую цепочку не создаём
        context.job.schedule_removal()

async def start(update, context: ContextTypes.DEFAULT_TYPE):
#по старту будильнек каждые 24 ч
    context.job_queue.run_once(
        callback=reminder,
        when=timedelta(hours=24),
        user_id=update.message.from_user.id
    )
    await update.message.reply_text("Буду писать тебе раз в сутки, если не будешь заходить.")


