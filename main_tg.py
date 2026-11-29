import logging
import os
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    filters,
    ConversationHandler,
    PicklePersistence,
    CallbackQueryHandler,
)

# ===========================
from dotenv import load_dotenv

from handlers.main_menu_handlers import settings, get_users_class, change_class, main_menu

from handlers.start_handler import start

from handlers.gpt_handlers import start_gpt, ask_gpt, back as gpt_back

from handlers.victorina_handlers import victor_asver, victor_topic, back, get_ansver

from handlers.trening_handlers import start_kontrol,hp_kontrol, handle_text_answer
from handlers.whisper import handle_voice

from config.states import (
    GET_CLASS,
    GPT,
    MAIN_MENU,
    GET_VICTOR_TOPIC,
    SETTINGS,
    GET_VICTOR_ANSWER,
    KONTROL,
    GET_KONTROL_ANSWER,
    TEMPLES
)
from db.database import create_tables
from handlers.whisper import transcribe_voice
from handlers.schedule import (
    start_schedule,
    handle_photo,
    schedule_added,
    open_schedule,
    request_schedule_deletion,
    confirm_schedule_deletion,
    cancel_schedule_deletion,
    request_subject_deletion,
    confirm_subject_deletion,
    cancel_subject_deletion,
    save_schedule_edit,
)
from config.states import EDITING_DESC
# =====================================================================
load_dotenv()

# логирование
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
# ------------------------------------------------------------------------

if __name__ == "__main__":
    persistence = PicklePersistence("bot_cache")
    application = (
        ApplicationBuilder()
        .token(os.getenv("TOKEN"))
        .post_init(create_tables)
        .persistence(persistence)
        .build()
    )

    # Handler - обработчик
    conv_handler = ConversationHandler(
        entry_points=[CommandHandler("start", start)],
        states={
            GET_CLASS: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, get_users_class),
                MessageHandler(filters.VOICE, handle_voice),
            ],
            MAIN_MENU: [
                MessageHandler(filters.Regex("Настройки"), settings),
                MessageHandler(filters.VOICE, handle_voice),
                CallbackQueryHandler(start_gpt, pattern="gpt_ask"),
                CallbackQueryHandler(victor_topic, pattern="victor"),
                CallbackQueryHandler(change_class, pattern="settings"),
                CallbackQueryHandler(start_kontrol, pattern="kontrol"),
                CallbackQueryHandler(start_schedule, pattern="start_schedule"),
                CallbackQueryHandler(open_schedule, pattern="open_schedule"),

            ],
            GPT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, ask_gpt),
                MessageHandler(filters.VOICE, handle_voice),
                CallbackQueryHandler(gpt_back, pattern="back"),
            ],
            GET_VICTOR_TOPIC: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, victor_asver),
                MessageHandler(filters.VOICE, handle_voice),
                CallbackQueryHandler(back, pattern="back"),
            ],
            GET_VICTOR_ANSWER: [
                CallbackQueryHandler(get_ansver),  # кнопчки
            ],
            SETTINGS: [
                CallbackQueryHandler(change_class, pattern="change_class"),
                CallbackQueryHandler(back, pattern="back"),
            ],
            KONTROL: [
                CallbackQueryHandler(back, pattern="back"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, hp_kontrol),
                MessageHandler(filters.VOICE, handle_voice),
            ],
            GET_KONTROL_ANSWER:[
                MessageHandler(filters.VOICE, handle_voice), 
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_answer),
                CallbackQueryHandler(back, pattern="back"),
            ],
            TEMPLES:[
                MessageHandler(filters.PHOTO,handle_photo),
                CallbackQueryHandler(schedule_added, pattern="schedule_added"),
                CallbackQueryHandler(main_menu, pattern="main_menu"),
                CallbackQueryHandler(
                    request_schedule_deletion, pattern="request_schedule_deletion"
                ),
                CallbackQueryHandler(
                    confirm_schedule_deletion, pattern="confirm_schedule_deletion"
                ),
                CallbackQueryHandler(
                    cancel_schedule_deletion, pattern="cancel_schedule_deletion"
                ),
                CallbackQueryHandler(back, pattern="back"),
            ],
            EDITING_DESC:[
                MessageHandler(filters.TEXT & ~filters.COMMAND, save_schedule_edit),
                MessageHandler(filters.VOICE, handle_voice),
                CallbackQueryHandler(
                    request_subject_deletion, pattern="request_subject_deletion"
                ),
                CallbackQueryHandler(
                    confirm_subject_deletion, pattern="confirm_subject_deletion"
                ),
                CallbackQueryHandler(
                    cancel_subject_deletion, pattern="cancel_subject_deletion"
                ),
                CallbackQueryHandler(back, pattern="back"), 
            ],
        },
        fallbacks=[CommandHandler("start", start)],  # то что будет всегда работать
        persistent=True,
        name="conv_hand",
    )
    # application.job_queue.run_daily()
    application.add_handler(conv_handler)
    application.run_polling()
