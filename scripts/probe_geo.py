import asyncio
import time
import traceback

from dotenv import load_dotenv

load_dotenv(".env", override=True)

from services.topic_context import get_topic_context

TITLE = "§ 1. Как вы будете изучать географию в 7 классе"


async def main() -> None:
    started = time.time()
    try:
        text = await get_topic_context(100000001, TITLE)
        print("OK", len(text), "символов за", round(time.time() - started, 1), "с")
        print("начало:", text[:100].replace("\n", " "))
    except Exception:  # noqa: BLE001
        traceback.print_exc()


asyncio.run(main())
