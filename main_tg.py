import logging
import os
from pathlib import Path

from telegram import BotCommand, Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    filters,
    ConversationHandler,
    CallbackQueryHandler,
    PicklePersistence,
)

# ===========================
from dotenv import load_dotenv

from handlers.main_menu_handlers import (
    settings,
    get_users_class,
    change_class,
    main_menu,
    topic_stub,
    help_command,
    fallback_menu,
    back as menu_back,
    restart_callback,
)

from handlers.toc_menu import (
    go_back as toc_go_back,
    send_body as toc_send_body,
    send_exercises as toc_send_exercises,
    send_summary as toc_send_summary,
    send_pdf as toc_send_pdf,
    show_chapter as toc_show_chapter,
    show_item as toc_show_item,
    show_section as toc_show_section,
    start_mode as toc_start_mode,
    flip_page as toc_flip_page,
    open_flat_callback as toc_open_flat,
    with_book_fallback,
    mark_item_done as toc_mark_done,
    toggle_done_view as toc_toggle_done,
    restore_item as toc_restore,
)

from handlers.topic_menu import (
    open_topics,
    show_legacy_topics,
    pick_topic,
    flip_page,
    run_mode,
    select_day,
    select_subject,
    show_done_topics,
    show_pending_topics,
    mark_topic_done,
    open_subject_study,
    ask_homework,
    show_full_chapter,
    show_chapter_pdf,
)

from handlers.start_handler import start, edit_subject_description

# Кнопки структуры в старых сообщениях после рестарта: учебник берём из узла.
for _toc_name in (
    "toc_send_body",
    "toc_send_exercises",
    "toc_send_summary",
    "toc_send_pdf",
    "toc_show_chapter",
    "toc_show_item",
    "toc_show_section",
    "toc_start_mode",
    "toc_go_back",
    "toc_flip_page",
    "toc_open_flat",
    "toc_mark_done",
    "toc_toggle_done",
):
    if _toc_name in globals():
        globals()[_toc_name] = with_book_fallback(globals()[_toc_name])

from handlers.onboarding import (
    show_onboarding,
    onb_schedule,
    open_subjects,
    toggle_subject,
    add_subject_prompt,
    add_subject_save,
    finish_onboarding,
)

from handlers.gpt_handlers import (
    start_gpt,
    ask_gpt,
    back as gpt_back,
    handle_topic_text,
    TOPIC_REQUEST_PATTERN,
)
from handlers.nav import go_back

from handlers.book_upload import (
    attach_book_pdf,
    handle_cover_photo,
    start_cover_upload,
    start_book_upload,
    handle_book_document,
    upload_toc_prompt,
    handle_toc_photo,
    book_done,
    show_my_books,
    confirm_book_delete,
    delete_book,
    cancel_book_delete,
)

from handlers.victorina_handlers import (
    victor_asver,
    victor_topic,
    back,
    get_ansver,
    victor_again,
)

from handlers.trening_handlers import start_kontrol, hp_kontrol, handle_text_answer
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
    TEMPLES,
    ONBOARDING,
    SUBJECTS_SETUP,
    ADD_SUBJECT,
    BOOK_PDF,
    BOOK_PHOTOS,
    BOOK_TOC,
    MANUAL_DAY,
    MANUAL_TEXT,
    MANUAL_PREVIEW,
)
from db.database import create_tables
from handlers.whisper import transcribe_voice
from handlers.schedule import (
    start_schedule,
    handle_photo,
    schedule_photo_fallback,
    schedule_added,
    open_schedule,
    open_schedule_day_max,
    open_subject_card_max,
    start_schedule_day_picker,
    open_archive_max,
    request_schedule_deletion,
    confirm_schedule_deletion,
    cancel_schedule_deletion,
    request_subject_deletion,
    confirm_subject_deletion,
    cancel_subject_deletion,
    save_schedule_edit,
    restore_subject,
    manual_add,
    manual_day,
    manual_lesson_text,
    manual_save,
    manual_cancel,
)
from config.states import EDITING_DESC
# логирование
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
# Сетевые клиенты не должны писать URL запросов (там бывает токен) на уровне INFO.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
# ------------------------------------------------------------------------

logger = logging.getLogger(__name__)


async def on_error(update, context) -> None:
    """Не дать боту молчать: любое падение обработчика — видимый текст ученику.

    В лог пишется только тип исключения, без Update и без текста запроса.
    """
    logger.warning("Update failed: %s", type(context.error).__name__, exc_info=context.error)
    chat = getattr(update, "effective_chat", None) if update else None
    if chat is None:
        return
    try:
        await context.bot.send_message(
            chat.id,
            "Не удалось выполнить действие. Попробуй ещё раз или нажми «Начать заново».",
        )
    except Exception:  # noqa: BLE001 — сообщение об ошибке не должно падать само
        logger.warning("Не удалось отправить сообщение об ошибке")


async def post_init(application) -> None:
    """Создать таблицы и показать команды в меню Telegram."""
    await create_tables(application)
    await application.bot.set_my_commands(
        [
            BotCommand("start", "Начать заново"),
            BotCommand("help", "Справка"),
            BotCommand("menu", "Главное меню"),
        ]
    )


def _navigation_handlers() -> list[CallbackQueryHandler]:
    """Кнопки перехода, которые могут начать диалог или сменить его состояние."""
    routes = (
        (r"^tsubj:\d+$", select_subject),
        (r"^subj_study:\d+$", open_subject_study),
        (r"^subj_desc:\d+$", edit_subject_description),
        (r"^hw_ask:\d+$", ask_homework),
        (r"^tday:(1|2|all)$", select_day),
        (r"^tshow:done$", show_done_topics),
        (r"^tshow:todo$", show_pending_topics),
        (r"^tdone:\d+$", mark_topic_done),
        (r"^t:\d+$", pick_topic),
        (r"^tp:\d+$", flip_page),
        (r"^mode:(quiz|ktrl|ask|sum):\d+$", run_mode),
        (r"^topic_start$", open_topics),
        (r"^main_menu$", main_menu),
        (r"^nav_back$", go_back),
        (r"^settings(_menu)?$", settings),
        (r"^book_list$", show_my_books),
        (r"^book_del:\d+$", confirm_book_delete),
        (r"^book_del_yes:\d+$", delete_book),
        (r"^book_del_cancel$", cancel_book_delete),
        (r"^restore_subject:\d+$", restore_subject),
        (r"^restart_dialog$", restart_callback),
        (r"^full_chapter:\d+$", show_full_chapter),
        (r"^chapterpdf:\d+$", show_chapter_pdf),
        (r"^legacytopics:\d+$", show_legacy_topics),
        (r"^tocch:\d+$", toc_show_chapter),
        (r"^tocsec:\d+$", toc_show_section),
        (r"^tocit:\d+$", toc_show_item),
        (r"^tocb:\d+$", toc_send_body),
        (r"^tocpdf:\d+$", toc_send_pdf),
        (r"^toce:\d+$", toc_send_exercises),
        (r"^tocs:\d+$", toc_send_summary),
        (r"^tocback:\d+$", toc_go_back),
        (r"^tocmode:(quiz|ktrl|ask):\d+$", toc_start_mode),
        (r"^tocp:\d+$", toc_flip_page),
        (r"^tocflat:\d+$", toc_open_flat),
        (r"^tocdone:\d+$", toc_mark_done),
        (r"^tocpd:[01]$", toc_toggle_done),
        (r"^tocrestore:\d+$", toc_restore),
        (r"^start_schedule$", start_schedule),
        (r"^open_schedule$", open_schedule),
        (r"^schday:\d+$", open_schedule_day_max),
        (r"^schitem:\d+$", open_subject_card_max),
        (r"^sched_del_start$", start_schedule_day_picker),
        (r"^open_archive$", open_archive_max),
        (r"^onb_schedule$", onb_schedule),
        (r"^onb_subjects$", open_subjects),
        (r"^onb_skip$", finish_onboarding),
        (r"^subj_open$", open_subjects),
        (r"^subj_t:\d+$", toggle_subject),
        (r"^subj_done$", finish_onboarding),
        (r"^subj_add$", add_subject_prompt),
        (r"^change_class$", change_class),
        (r"^book_start$", start_book_upload),
        (r"^book_toc:\d+$", upload_toc_prompt),
        (r"^book_cover$", start_cover_upload),
        (r"^book_attach:\d+$", attach_book_pdf),
        (r"^manual_add$", manual_add),
        (r"^gpt_ask$", start_gpt),
        (r"^victor$", victor_topic),
        (r"^kontrol$", start_kontrol),
    )
    return [CallbackQueryHandler(callback, pattern=pattern) for pattern, callback in routes]


def build_conversation_handler() -> ConversationHandler:
    """Диалог бота: темы, режимы, настройки и учебник."""
    navigation = _navigation_handlers()
    return ConversationHandler(
        entry_points=[
            CommandHandler("start", start),
            CommandHandler("help", help_command),
            CommandHandler("menu", main_menu),
            # Фото без активного сценария (например, сразу после перезапуска)
            # входит в загрузку расписания — иначе бот молчит.
            MessageHandler(filters.PHOTO, schedule_photo_fallback),
            *navigation,
        ],
        states={
            GET_CLASS: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, get_users_class),
                MessageHandler(filters.VOICE, handle_voice),
            ],
            MAIN_MENU: [
                MessageHandler(filters.Regex(TOPIC_REQUEST_PATTERN), handle_topic_text),
                MessageHandler(filters.VOICE, handle_voice),
                # Фото прямо из меню — это загрузка расписания: ученик не обязан
                # сначала заходить в «Добавить расписание».
                MessageHandler(filters.PHOTO, handle_photo),
                CallbackQueryHandler(open_topics, pattern="topic_start"),
                CallbackQueryHandler(manual_add, pattern=r"^manual_add$"),
                CallbackQueryHandler(select_day, pattern=r"^tday:(1|2|all)$"),
                CallbackQueryHandler(select_subject, pattern=r"^tsubj:\d+$"),
                CallbackQueryHandler(
                    open_subject_study, pattern=r"^subj_study:\d+$"
                ),
                CallbackQueryHandler(
                    edit_subject_description, pattern=r"^subj_desc:\d+$"
                ),
                CallbackQueryHandler(ask_homework, pattern=r"^hw_ask:\d+$"),
                CallbackQueryHandler(show_done_topics, pattern=r"^tshow:done$"),
                CallbackQueryHandler(show_pending_topics, pattern=r"^tshow:todo$"),
                CallbackQueryHandler(mark_topic_done, pattern=r"^tdone:\d+$"),
                CallbackQueryHandler(pick_topic, pattern=r"^t:\d+$"),
                CallbackQueryHandler(flip_page, pattern=r"^tp:\d+$"),
                CallbackQueryHandler(run_mode, pattern=r"^mode:(quiz|ktrl|ask|sum):\d+$"),
                CallbackQueryHandler(toc_show_chapter, pattern=r"^tocch:\d+$"),
                CallbackQueryHandler(toc_show_section, pattern=r"^tocsec:\d+$"),
                CallbackQueryHandler(toc_show_item, pattern=r"^tocit:\d+$"),
                CallbackQueryHandler(toc_send_body, pattern=r"^tocb:\d+$"),
                CallbackQueryHandler(toc_send_pdf, pattern=r"^tocpdf:\d+$"),
                CallbackQueryHandler(toc_send_exercises, pattern=r"^toce:\d+$"),
                CallbackQueryHandler(toc_send_summary, pattern=r"^tocs:\d+$"),
                CallbackQueryHandler(toc_go_back, pattern=r"^tocback:\d+$"),
                CallbackQueryHandler(toc_start_mode, pattern=r"^tocmode:(quiz|ktrl|ask):\d+$"),
                CallbackQueryHandler(toc_flip_page, pattern=r"^tocp:\d+$"),
                CallbackQueryHandler(toc_open_flat, pattern=r"^tocflat:\d+$"),
                CallbackQueryHandler(toc_mark_done, pattern=r"^tocdone:\d+$"),
                CallbackQueryHandler(toc_toggle_done, pattern=r"^tocpd:[01]$"),
                CallbackQueryHandler(toc_restore, pattern=r"^tocrestore:\d+$"),
                CallbackQueryHandler(show_legacy_topics, pattern=r"^legacytopics:\d+$"),
                CallbackQueryHandler(settings, pattern=r"^settings(_menu)?$"),
                # «Загрузить учебник» из карточки предмета без учебника.
                CallbackQueryHandler(start_book_upload, pattern="book_start"),
                # «Удалить предмет» из карточки расписания.
                CallbackQueryHandler(
                    request_subject_deletion, pattern="request_subject_deletion"
                ),
                CallbackQueryHandler(main_menu, pattern="main_menu"),
                # Старые сообщения меню остаются рабочими: режимы и расписание.
                CallbackQueryHandler(start_gpt, pattern="gpt_ask"),
                CallbackQueryHandler(victor_topic, pattern="victor"),
                CallbackQueryHandler(start_kontrol, pattern="kontrol"),
                CallbackQueryHandler(start_schedule, pattern="start_schedule"),
                CallbackQueryHandler(open_schedule, pattern="open_schedule"),
            ],
            GPT: [
                CallbackQueryHandler(mark_topic_done, pattern=r"^tdone:\d+$"),
                CallbackQueryHandler(
                    open_subject_study, pattern=r"^subj_study:\d+$"
                ),
                CallbackQueryHandler(
                    edit_subject_description, pattern=r"^subj_desc:\d+$"
                ),
                CallbackQueryHandler(ask_homework, pattern=r"^hw_ask:\d+$"),
                CallbackQueryHandler(show_done_topics, pattern=r"^tshow:done$"),
                CallbackQueryHandler(show_pending_topics, pattern=r"^tshow:todo$"),
                # Выход из ассистента обновляет состояние диалога, а не только
                # рисует предыдущий экран.
                CallbackQueryHandler(go_back, pattern="nav_back"),
                CallbackQueryHandler(main_menu, pattern="main_menu"),
                # Короткие просьбы идут раньше общего вопроса: иначе ask_gpt
                # перехватил бы «перескажи кратко» и «реши задачу».
                MessageHandler(filters.Regex(TOPIC_REQUEST_PATTERN), handle_topic_text),
                MessageHandler(filters.TEXT & ~filters.COMMAND, ask_gpt),
                MessageHandler(filters.VOICE, handle_voice),
                CallbackQueryHandler(gpt_back, pattern="back"),
            ],
            GET_VICTOR_TOPIC: [
                CallbackQueryHandler(mark_topic_done, pattern=r"^tdone:\d+$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, victor_asver),
                MessageHandler(filters.VOICE, handle_voice),
                CallbackQueryHandler(back, pattern="back"),
                CallbackQueryHandler(go_back, pattern="nav_back"),
                CallbackQueryHandler(main_menu, pattern="main_menu"),
            ],
            GET_VICTOR_ANSWER: [
                CallbackQueryHandler(mark_topic_done, pattern=r"^tdone:\d+$"),
                CallbackQueryHandler(victor_again, pattern="victor_again"),
                CallbackQueryHandler(go_back, pattern="nav_back"),
                CallbackQueryHandler(main_menu, pattern="main_menu"),
                CallbackQueryHandler(get_ansver, pattern=r"^v:\d+:\d+\.?$"),
            ],
            SETTINGS: [
                CallbackQueryHandler(settings, pattern=r"^settings(_menu)?$"),
                CallbackQueryHandler(manual_add, pattern=r"^manual_add$"),
                CallbackQueryHandler(change_class, pattern="change_class"),
                CallbackQueryHandler(start_schedule, pattern="start_schedule"),
                CallbackQueryHandler(open_schedule, pattern="open_schedule"),
                CallbackQueryHandler(open_subjects, pattern="subj_open"),
                CallbackQueryHandler(start_book_upload, pattern="book_start"),
                CallbackQueryHandler(main_menu, pattern="main_menu"),
                CallbackQueryHandler(menu_back, pattern="back"),
                CallbackQueryHandler(go_back, pattern="nav_back"),
            ],
            MANUAL_DAY: [
                CallbackQueryHandler(manual_day, pattern=r"^manual_day:[1-7]$"),
                CallbackQueryHandler(manual_cancel, pattern="^manual_cancel$"),
            ],
            MANUAL_TEXT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, manual_lesson_text),
                CallbackQueryHandler(manual_cancel, pattern="^manual_cancel$"),
            ],
            MANUAL_PREVIEW: [
                CallbackQueryHandler(manual_save, pattern="^manual_save$"),
                CallbackQueryHandler(manual_cancel, pattern="^manual_cancel$"),
            ],
            BOOK_PDF: [
                MessageHandler(filters.Document.PDF, handle_book_document),
                MessageHandler(filters.PHOTO, handle_toc_photo),
                CallbackQueryHandler(upload_toc_prompt, pattern=r"^book_toc$"),
                CallbackQueryHandler(book_done, pattern="book_done"),
                CallbackQueryHandler(settings, pattern=r"^settings(_menu)?$"),
            ],
            BOOK_PHOTOS: [
                MessageHandler(filters.PHOTO, handle_cover_photo),
            ],
            BOOK_TOC: [
                MessageHandler(filters.PHOTO, handle_toc_photo),
                MessageHandler(filters.Document.PDF, handle_book_document),
                CallbackQueryHandler(book_done, pattern="book_done"),
                CallbackQueryHandler(start_book_upload, pattern="book_start"),
            ],
            KONTROL: [
                CallbackQueryHandler(mark_topic_done, pattern=r"^tdone:\d+$"),
                CallbackQueryHandler(back, pattern="back"),
                CallbackQueryHandler(go_back, pattern="nav_back"),
                CallbackQueryHandler(main_menu, pattern="main_menu"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, hp_kontrol),
                MessageHandler(filters.VOICE, handle_voice),
            ],
            GET_KONTROL_ANSWER: [
                CallbackQueryHandler(mark_topic_done, pattern=r"^tdone:\d+$"),
                MessageHandler(filters.VOICE, handle_voice),
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_answer),
                CallbackQueryHandler(back, pattern="back"),
                CallbackQueryHandler(go_back, pattern="nav_back"),
                CallbackQueryHandler(main_menu, pattern="main_menu"),
            ],
            TEMPLES: [
                MessageHandler(filters.PHOTO, handle_photo),
                CallbackQueryHandler(schedule_added, pattern="schedule_added"),
                CallbackQueryHandler(manual_add, pattern=r"^manual_add$"),
                CallbackQueryHandler(
                    open_subject_study, pattern=r"^subj_study:\d+$"
                ),
                CallbackQueryHandler(
                    edit_subject_description, pattern=r"^subj_desc:\d+$"
                ),
                CallbackQueryHandler(ask_homework, pattern=r"^hw_ask:\d+$"),
                CallbackQueryHandler(
                    request_subject_deletion, pattern="request_subject_deletion"
                ),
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
                CallbackQueryHandler(menu_back, pattern="back"),
            ],
            EDITING_DESC: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, save_schedule_edit),
                MessageHandler(filters.VOICE, handle_voice),
                CallbackQueryHandler(
                    open_subject_study, pattern=r"^subj_study:\d+$"
                ),
                CallbackQueryHandler(
                    edit_subject_description, pattern=r"^subj_desc:\d+$"
                ),
                CallbackQueryHandler(
                    request_subject_deletion, pattern="request_subject_deletion"
                ),
                CallbackQueryHandler(
                    confirm_subject_deletion, pattern="confirm_subject_deletion"
                ),
                CallbackQueryHandler(
                    cancel_subject_deletion, pattern="cancel_subject_deletion"
                ),
                CallbackQueryHandler(menu_back, pattern="back"),
            ],
            ONBOARDING: [
                CallbackQueryHandler(onb_schedule, pattern="onb_schedule"),
                CallbackQueryHandler(open_subjects, pattern="onb_subjects"),
                CallbackQueryHandler(finish_onboarding, pattern="onb_skip"),
            ],
            SUBJECTS_SETUP: [
                CallbackQueryHandler(toggle_subject, pattern=r"^subj_t:\d+$"),
                CallbackQueryHandler(add_subject_prompt, pattern="subj_add"),
                CallbackQueryHandler(finish_onboarding, pattern="subj_done"),
                CallbackQueryHandler(open_subjects, pattern="subj_open"),
                CallbackQueryHandler(onb_schedule, pattern="onb_schedule"),
            ],
            ADD_SUBJECT: [
                # В этом состоянии принимаем только текст с названием предмета.
                MessageHandler(filters.TEXT & ~filters.COMMAND, add_subject_save),
                CallbackQueryHandler(open_subjects, pattern="subj_open"),
                CallbackQueryHandler(finish_onboarding, pattern="subj_done"),
            ],
        },
        fallbacks=[
            *navigation,
            CommandHandler("start", start),
            CommandHandler("help", help_command),
            CommandHandler("menu", main_menu),
        ],
        persistent=False,
        name="conv_hand",
    )


class FallbackTextHandler(MessageHandler):
    """Текст вне сценария: меню только если диалог его не обработал.

    Диалог живёт в группе 0, этот обработчик — в группе 1. PTB запускает
    все группы, поэтому без проверки «Я рядом» пришло бы вторым сообщением
    сразу после ответа ассистента.
    """

    def __init__(self, conversation: ConversationHandler):
        super().__init__(filters.TEXT & ~filters.COMMAND, fallback_menu)
        self._conversation = conversation

    def check_update(self, update):
        if (
            isinstance(update, Update)
            and self._conversation.check_update(update) is not None
        ):
            return None
        return super().check_update(update)


async def debug_callback(update, context) -> None:
    """Диагностика: показать в логе callback, который никто не обработал."""
    data = getattr(update.callback_query, "data", None) if update.callback_query else None
    logger.warning("Необработанный callback: %r", data)
    if update.callback_query:
        await update.callback_query.answer(
            "Кнопка устарела, открой меню заново", show_alert=False
        )


def register_handlers(application) -> ConversationHandler:
    """Зарегистрировать диалог и глобальные кнопки — единый источник правды."""
    conv_handler = build_conversation_handler()
    # Диалог — группа 0. Внутри группы PTB берёт только первый совпавший
    # обработчик, поэтому текст в состоянии GPT достаётся ask_gpt, а не меню.
    application.add_handler(conv_handler, group=0)

    # Глобальный текст — группа 1: срабатывает, только если диалог сообщение
    # не взял (в GPT это ask_gpt, в MAIN_MENU — короткие просьбы).
    application.add_handler(FallbackTextHandler(conv_handler), group=1)

    application.add_handler(CallbackQueryHandler(debug_callback), group=0)
    return conv_handler


if __name__ == "__main__":
    # В окружении может висеть чужой TOKEN. Telegram берёт настройки из .env.
    load_dotenv(override=True)
    # Состояние диалога и данные ученика переживают перезапуск: иначе после
    # рестарта вопросы и фото падают в общий fallback («Я рядом…»).
    state_path = Path(__file__).resolve().parent / "storage" / "bot_state.pickle"
    application = (
        ApplicationBuilder()
        .token(os.getenv("TOKEN"))
        .persistence(PicklePersistence(str(state_path)))
        # PTB не читает HTTP(S)_PROXY из окружения: прокси задаётся явно.
        .proxy(os.getenv("BOT_PROXY") or None)
        .connect_timeout(30)
        .read_timeout(30)
        .write_timeout(30)
        .pool_timeout(30)
        .post_init(post_init)
        .build()
    )

    register_handlers(application)
    application.add_error_handler(on_error)
    application.run_polling()
