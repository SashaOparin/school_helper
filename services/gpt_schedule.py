"""Распознавание школьного расписания с фотографии.

Function-calling больше не используется: модель возвращает строгий JSON,
пакет проверяется до записи в базу. При невалидном ответе поднимается
ValueError, чтобы вызывающий код не показывал ученику ложный успех.
"""

import asyncio
import json
import logging
import re

from db.schedule_crud import add_schedule_items, set_user_shift
from services import llm

logger = logging.getLogger(__name__)

WEEKDAYS = (
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
)

MAX_ITEMS = 40
MAX_SUBJECT_LENGTH = 100
MAX_ROOM_LENGTH = 20

# Время допускается как HH:MM; один знак часа нормализуется до двух.
TIME_PATTERN = re.compile(r"^([01]?[0-9]|2[0-3]):([0-5][0-9])$")

SYSTEM_PROMPT = """Ты помощник по школьному расписанию. По фотографии распознай расписание уроков.
Верни СТРОГО один JSON-объект без текста вокруг, без markdown и без пояснений:
{"shift": 0, "schedule_items": [{"day": "понедельник", "subject": "Математика", "start_time": "09:00", "end_time": "09:45", "number_subject": 1, "room": "12"}]}
Правила:
- shift — 1 для первой смены, 2 для второй; если смена не указана или не читается, поставь 0;
- day — один из: понедельник, вторник, среда, четверг, пятница, суббота, воскресенье (строчными буквами);
- subject — название предмета как на фотографии;
- start_time и end_time — время урока в формате HH:MM; если время не видно или его нельзя уверенно прочитать, оставь пустую строку и не придумывай время;
- number_subject — сохрани напечатанный номер урока от 1 до 12, не нумеруй заново; если номер не читается, поставь 0;
- room — только номер или название кабинета без слова «каб.»; если кабинета нет, оставь пустую строку;
- если в одной ячейке несколько предметов, верни каждый отдельной записью с одинаковыми day, start_time и number_subject;
- ничего кроме JSON не пиши."""

USER_PROMPT = (
    "Распознай расписание с фотографии и верни строго JSON по правилам, "
    "без текста вокруг."
)

# Повторный запрос после неудачи разбора: та же фотография, жёстче промпт.
STRICT_USER_PROMPT = (
    "Верни ТОЛЬКО JSON, без пояснений и без markdown. "
    "Распознай расписание с этого же фото и верни строго один JSON-объект "
    "по правилам из системного сообщения."
)

MAX_RECOGNITION_ATTEMPTS = 2
MAX_LLM_FAILURES = 4
FIRST_ATTEMPT_MAX_TOKENS = 2500
RETRY_MAX_TOKENS = 4000


class ScheduleParseError(ValueError):
    """Ответ модели не удалось привести к JSON-объекту расписания.

    Отдельный тип нужен вызывающему коду: только на такой сбой имеет смысл
    один раз повторить запрос с ужесточённым промптом, тогда как ошибки
    валидации полей повторять бессмысленно.
    """


_FENCE_RE = re.compile(
    r"```(?:json)?(.*?)```",
    re.DOTALL | re.IGNORECASE,
)


def _strip_code_fence(raw: str) -> str:
    """Убрать markdown-забор вокруг JSON, если модель его добавила."""
    if not isinstance(raw, str):
        raise ScheduleParseError("Расписание: ответ модели должен быть строкой JSON")
    text = raw.strip()
    match = _FENCE_RE.search(text)
    if match is not None:
        return match.group(1).strip()
    # Незакрытый забор: ```json в начале и/или ``` в конце.
    text = re.sub(r"^```(?:json)?", "", text, flags=re.IGNORECASE)
    text = re.sub(r"```$", "", text)
    return text.strip()


def _match_brace(text: str, start: int) -> int | None:
    """Вернуть индекс закрывающей скобки для ``{`` в позиции ``start``.

    Учитываются строки и экранирование: скобки внутри строковых значений
    не меняют глубину вложенности.
    """
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index
    return None


def _balanced_objects(text: str) -> list[str]:
    """Найти в тексте сбалансированные объекты ``{...}`` по порядку."""
    objects: list[str] = []
    index = 0
    while index < len(text):
        if text[index] != "{":
            index += 1
            continue
        end = _match_brace(text, index)
        if end is None:
            index += 1
            continue
        objects.append(text[index : end + 1])
        index = end + 1
    return objects


def _json_candidates(text: str) -> list[str]:
    """Кандидаты на JSON: весь текст, первый объект, последний, остальные.

    Первый объект — обычный случай аккуратного ответа; последний нужен,
    когда перед расписанием модель вставила другой, неполный объект.
    """
    candidates = [text]
    objects = _balanced_objects(text)
    if objects:
        candidates.append(objects[0])
        candidates.append(objects[-1])
        candidates.extend(objects[1:-1])

    unique: list[str] = []
    for candidate in candidates:
        if candidate and candidate not in unique:
            unique.append(candidate)
    return unique


def _find_schedule_payload(text: str) -> dict:
    """Выбрать из ответа объект, в котором есть список ``schedule_items``."""
    saw_object = False
    for candidate in _json_candidates(text):
        try:
            payload = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        saw_object = True
        if isinstance(payload.get("schedule_items"), list):
            return payload
    if saw_object:
        raise ScheduleParseError("Расписание: в ответе нет списка schedule_items")
    raise ScheduleParseError(
        "Расписание: модель вернула ответ не в формате JSON — "
        "объект расписания не найден"
    )


def _clean_time(value) -> str:
    """Проверить время и вернуть HH:MM; пустая строка допускается."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Расписание: время должно быть строкой")
    text = value.strip()
    if not text:
        return ""
    match = TIME_PATTERN.fullmatch(text)
    if match is None:
        raise ValueError("Расписание: время должно быть в формате HH:MM")
    hour, minute = match.groups()
    return f"{int(hour):02d}:{minute}"


def _clean_text(value, field: str, max_length: int, required: bool) -> str:
    """Проверить строковое поле и вернуть его без лишних пробелов."""
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"Расписание: поле {field} должно быть строкой")
    text = " ".join(value.split())
    if not text and required:
        raise ValueError(f"Расписание: поле {field} не может быть пустым")
    if len(text) > max_length:
        raise ValueError(f"Расписание: поле {field} длиннее {max_length} символов")
    return text


def _clean_number(value) -> int:
    """Номер урока: целое 0..12 (0 — номер не читается)."""
    if isinstance(value, bool):
        raise ValueError("Расписание: number_subject должен быть числом")
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if not isinstance(value, int):
        raise ValueError("Расписание: number_subject должен быть числом")
    if not 0 <= value <= 12:
        raise ValueError("Расписание: number_subject должен быть от 0 до 12")
    return value


def _clean_room(value) -> str:
    """Убрать служебный префикс и проверить длину кабинета."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Расписание: поле room должно быть строкой")
    text = " ".join(value.split())
    text = re.sub(r"^(?:кабинет|каб\.)\s*", "", text, flags=re.IGNORECASE).strip()
    if len(text) > MAX_ROOM_LENGTH:
        raise ValueError(
            f"Расписание: поле room длиннее {MAX_ROOM_LENGTH} символов"
        )
    return text


def _clean_shift(value) -> int:
    """Смена: 1 или 2; 0 означает, что смена не распознана."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("Расписание: shift должен быть числом 0, 1 или 2")
    if value not in (0, 1, 2):
        raise ValueError("Расписание: shift должен быть числом 0, 1 или 2")
    return value


def parse_schedule_response(raw: str) -> tuple[list[dict], int]:
    """Разобрать ответ модели и вернуть очищенные уроки и смену.

    Сначала снимается markdown-забор, затем берётся первый сбалансированный
    объект ``{...}`` (строки и экранирование учитываются), а если он не
    подошёл — последний. Так ответ с текстом вокруг или с лишним объектом
    перед расписанием всё равно разбирается.
    """
    text = _strip_code_fence(raw)
    payload = _find_schedule_payload(text)

    shift = _clean_shift(payload.get("shift", 0))
    items = payload.get("schedule_items")
    if not isinstance(items, list):
        raise ValueError("Расписание: в ответе нет списка schedule_items")
    if not 1 <= len(items) <= MAX_ITEMS:
        raise ValueError(f"Расписание: в пакете должно быть от 1 до {MAX_ITEMS} уроков")

    cleaned: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Расписание: элемент schedule_items должен быть объектом")

        day = item.get("day")
        if not isinstance(day, str) or day.strip().lower() not in WEEKDAYS:
            raise ValueError("Расписание: неизвестный день недели")

        start_time = _clean_time(item.get("start_time"))
        end_time = _clean_time(item.get("end_time"))
        if start_time and end_time:
            if end_time == start_time:
                end_time = ""
            elif end_time < start_time:
                raise ValueError("Расписание: конец урока раньше его начала")

        cleaned.append(
            {
                "day": day.strip().lower(),
                "subject": _clean_text(
                    item.get("subject"), "subject", MAX_SUBJECT_LENGTH, True
                ),
                "start_time": start_time,
                "end_time": end_time,
                # Урок без времени не стоит в сетке: номер, если модель его
                # придумала, не принимаем (иначе «Музыка» получает № 9).
                "number_subject": 0 if not start_time else _clean_number(
                    item.get("number_subject")
                ),
                "room": _clean_room(item.get("room")),
            }
        )
    return cleaned, shift


def parse_schedule_items(raw: str) -> list[dict]:
    """Совместимый интерфейс: вернуть только очищенный пакет уроков."""
    items, _shift = parse_schedule_response(raw)
    return items


async def get_schedule_from_gpt(tg_id: int, photo: str) -> int:
    """Распознать расписание с фотографии и записать его в базу.

    ``photo`` — data URL изображения. Возвращает число реально добавленных
    уроков: уроки, которые уже есть у ученика, не дублируются, поэтому
    повторная загрузка того же фото даёт 0.
    Если ответ модели не разбирается как JSON расписания, делается ровно
    одна повторная попытка с ужесточённым промптом; после второй неудачи
    поднимается ValueError с причиной и числом попыток — до записи в базу.
    """
    last_error = ""
    schedule_items: list[dict] = []
    shift = 0
    attempt = 0
    llm_failures = 0

    while True:
        attempt += 1
        if attempt == 1:
            user_prompt = USER_PROMPT
            max_tokens = FIRST_ATTEMPT_MAX_TOKENS
        else:
            user_prompt = STRICT_USER_PROMPT
            max_tokens = RETRY_MAX_TOKENS
            logger.warning(
                "Schedule recognition: повторный запрос, причина=%s", last_error
            )

        try:
            raw_answer = await llm.ask_image(
                SYSTEM_PROMPT,
                user_prompt,
                photo,
                max_tokens=max_tokens,
                timeout=60,
            )
        except llm.LLMError as exc:
            llm_failures += 1
            attempt -= 1
            logger.warning(
                "Schedule recognition: ошибка модели %d/%d: %s",
                llm_failures,
                MAX_LLM_FAILURES,
                str(exc),
            )
            if llm_failures >= MAX_LLM_FAILURES:
                raise
            await asyncio.sleep(min(5 * llm_failures, 20))
            continue

        logger.info(
            "Schedule recognition: attempt=%d, answer length=%d",
            attempt,
            len(raw_answer),
        )

        try:
            schedule_items, shift = parse_schedule_response(raw_answer)
        except ScheduleParseError as exc:
            last_error = str(exc)
            logger.warning(
                "Schedule recognition: попытка %d не разобрана (%s)",
                attempt,
                last_error,
            )
            if attempt >= MAX_RECOGNITION_ATTEMPTS:
                raise ValueError(
                    "Расписание: модель не вернула ответ в формате JSON после "
                    f"{MAX_RECOGNITION_ATTEMPTS} попыток. Последняя причина: {last_error}"
                ) from exc
            continue
        break

    added = await add_schedule_items(schedule_items, tg_id)
    if not isinstance(added, int):
        # Слой БД подменён (тесты, внешний код) и число не вернул: сохраняем
        # прежний контракт — считаем записанным весь распознанный пакет.
        added = len(schedule_items)
    if shift in (1, 2):
        await set_user_shift(tg_id, shift)
    logger.info(
        "Schedule recognition finished; added=%d of %d, shift=%d",
        added,
        len(schedule_items),
        shift,
    )
    return added
