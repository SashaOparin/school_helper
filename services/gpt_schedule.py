from openai import AsyncOpenAI
import json
from db.schedule_crud import add_schedule_items

TOOLS = [
    {
        "type": "function",
        "name": "add_schedule_items",
        "description": """
        Добавляет распознанное школьное расписание в базу данных.
        Вызывай только после того, как распознал все занятия.
        """,
        "parameters": {
            "type": "object",
            "properties": {
                "schedule_items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "day": {
                                "type": "string",
                                "enum": [
                                    "понедельник",
                                    "вторник",
                                    "среда",
                                    "четверг",
                                    "пятница",
                                    "суббота",
                                    "воскресенье"
                                ]
                            },
                            "subject": {
                                "type": "string"
                            },
                            "start_time": {
                                "type": "string",
                                "description": "Время начала урока в формате HH:MM; если не видно, оставь пустую строку."
                            },
                            "end_time": {
                                "type": "string",
                                "description": "Время конца урока в формате HH:MM; если не видно, оставь пустую строку."
                            },
                            "number_subject":{
                                "type": "integer"
                            },
                            
                        },
                        "required": [
                            "day",
                            "subject",
                            "start_time",
                            "end_time",
                            "number_subject",
                            
                        ],
                        "additionalProperties": False
                    }
                }
            },
            "required": ["schedule_items"],
            "additionalProperties": False
        },
        "strict": True
    }
]

async def get_schedule_from_gpt(tg_id: int, photo): 
    """
    Получает фотографию расписания и через механизм ИИ агента добавляет его в базу данных.
    """
    client = AsyncOpenAI()
    messages = [
        {
            "role": "system",
            "content": (
                "Ты помощник по школьному расписанию. Распознай расписание с фотографии "
                "и добавь его в базу данных. Для каждого урока обязательно распознай "
                "время начала и конца и запиши его в формате HH:MM. Если время не видно "
                "или его нельзя уверенно прочитать, оставь соответствующее поле пустым "
                "и не придумывай время."
            )
        },
        {
            "role": "user",
            "content": [{"type": "input_text", "text": f"Распиши расписание в формате дней. Используя инструменты добавь расписание в БД"},
                        {"type": "input_image", "image_url": photo}]
        }
    ]

    response = await client.responses.create(
        model="gpt-6-luna",
        input=messages,
        tools=TOOLS,
    )
    messages += response.output

    for item in response.output:
        if item.type == "function_call":
            if item.name == "add_schedule_items":
                
                schedule_items = json.loads(item.arguments)["schedule_items"]
                await add_schedule_items(schedule_items, tg_id)

                # 4. Provide function call results to the model
                messages.append(
                    {
                        "type": "function_call_output",
                        "call_id": item.call_id,
                        "output": schedule_items,
                    }
                )

    print(messages)


