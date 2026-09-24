from openai import AsyncOpenAI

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
                                "type": "string"
                            },
                            "end_time": {
                                "type": "string"
                            },
                            "number_subject":{
                                "type": "integer"
                            },
                            "tg_id":{
                                "type": "integer"
                            }
                        },
                        "required": [
                            "day",
                            "subject",
                            "start_time",
                            "end_time",
                            "number_subject",
                            "tg_id"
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

# Тебе дали фото расписания, пояснения к нему, к примеру пожелания ученика (если этого нет, попроси). Тебе нужно его распознать и расписать в текстовом формате. Главное - спроси, в какую смену учится ученик, и от неё исходи. Например: Понедельник - ты делаешь дз на вторник - русский, математика.
async def get_schedule_from_gpt(tg_id: int, photo): 
    """
    Получает фотографию расписания и через механизм ИИ агента добавляет его в базу данных.
    """
    client = AsyncOpenAI()
    messages = [
        {
            "role": "system",
            "content": "Ты помощник по школьному расписанию. Твоя задача - распознать школьное расписание с фотографии и добавить его в базу данных."
        },
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "Распиши расписание в формате дней. Используя инструменты добавь расписание в БД"},
                        {"type": "input_image", "image_url": photo}]
        }
    ]

    response = await client.responses.create(
        model="gpt-5.4-mini",
        input=messages,
        tools=TOOLS,
    )

    print(response.output_text)


