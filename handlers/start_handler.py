from telegram import Update
from telegram.ext import ContextTypes

from config.states import GET_CLASS, EDITING_DESC
from handlers.main_menu_handlers import main_menu
from handlers.schedule import ya_angl
from db.users_crud import create_user, get_user
from db.schedule_crud import get_schedule_item_by_id
 

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.delete()

    # Переход по ссылке предмета из списка расписания.
    if context.args and context.args[0].startswith("subject_"):
        subject_id = int(context.args[0].split("_")[1])
        subject = await get_schedule_item_by_id(update.effective_user.id, subject_id)

        if subject:
            # Удаляем приглашение 
            old_prompt_id = context.user_data.get("editing_prompt_id")
            if old_prompt_id:
                await context.bot.delete_message(
                    chat_id=update.effective_user.id,
                    message_id=old_prompt_id,
                )

            prompt_message = await context.bot.send_message(
                chat_id=update.effective_user.id,
                text=f"Напиши новое описание для «{subject['subject']}».",
            )
            # Сохраняем айди
            context.user_data["editing_id"] = subject_id
            context.user_data["editing_prompt_id"] = prompt_message.message_id

            return EDITING_DESC

    # с начала
    user = await get_user(update.effective_user.id)

    if not user:
        await create_user(update.effective_user.id, update.effective_user.username)
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"Привет, {update.effective_user.first_name}\nВ каком классе ты учишься?",
        )
        return GET_CLASS

    if context.user_data.get("class_user"):
        return await main_menu(update, context)
    else:
        if user["class"] is not None:
            context.user_data["class_user"] = user["class"]
            return await main_menu(update, context)
        else:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="Кажется, мы не знаем, в каком ты классе. Пожалуйста, укажи его.",
            )
            return GET_CLASS

    # На всякий случай если вдруг нефига не сработало
    return await main_menu(update, context)
