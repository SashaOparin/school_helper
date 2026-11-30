import json
from db.schedule_crud import get_schedule_items
from zoneinfo import ZoneInfo
from datetime import date, datetime

from services import llm

weekdays = [
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
]

TZ = ZoneInfo("Asia/Novosibirsk")
now = datetime.now(TZ)


def create_prompt(schedule_lst, user_prompt):
    payload = {"local_now": now.isoformat(), "weekday": weekdays[now.weekday()]}
    prompt = f"Моё расписание:{json.dumps(schedule_lst)}Мой запрос: {user_prompt}Полезная информация:{payload}"
    return prompt


async def get_assist_from_gpt(tg_id: int, user_prompt):
    """
    Отвечает на вопрос ученика по его расписанию.

    Ассистент работает только по данным расписания из базы: поиска в
    интернете у провайдера нет.
    """
    schedule_lst = await get_schedule_items(tg_id)

    day_order = {day: index for index, day in enumerate(weekdays)}

    def schedule_sort_key(schedule_item):
        day = str(schedule_item["day"]).strip().lower()
        if day in day_order:
            day_position = day_order[day]
        else:
            day_position = len(day_order)

        subject_number = schedule_item["number_subject"]
        if subject_number is None:
            subject_number = 999

        return day_position, subject_number

    schedule_lst.sort(key=schedule_sort_key)
    prompt = create_prompt(schedule_lst, user_prompt)
    answer_text = await llm.ask(
        "Ты помощник по школьному расписанию.",
        prompt,
        max_tokens=1200,
    )
    return answer_text
