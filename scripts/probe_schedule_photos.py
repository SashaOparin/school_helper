import asyncio
import base64
import sqlite3
import time
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(".env", override=True)

import handlers.schedule as sch
from db.schedule_crud import get_schedule_items
from services.gpt_schedule import get_schedule_from_gpt

UID = 999000111
IMAGES = [
    Path(r"C:\Users\Lenovo\AppData\Local\hermes\cache\documents\native-inputs\27c89a0171db545a97376c18d3f38074324350032210e7c43fe2b1a04b28e57b\dashboard_20261130_111319_f0982031_photo_5215395340796764238_y_f39703.jpg"),
    Path(r"C:\Users\Lenovo\AppData\Local\hermes\cache\documents\native-inputs\a16e851105bfb2c45eb16593670ece189bf1ea137ccd9d3d6b63d39f56f9438b\dashboard_20261130_111319_95050b7d_photo_5215395340796764237_y_0079ad.jpg"),
    Path(r"C:\Users\Lenovo\AppData\Local\hermes\cache\documents\native-inputs\a16102b7cfc97664ffe2c648e8b4410094d1ca434f190aa178aa872160075e2f\dashboard_20261130_111319_1d51305f_photo_5215395340796764141_y_c3bbcd.jpg"),
]


async def main() -> None:
    conn = sqlite3.connect("lead.db")
    conn.execute("delete from schedule where tg_id=?", (UID,))
    conn.commit()
    conn.close()

    for idx, path in enumerate(IMAGES, 1):
        if not path.exists():
            print(f"{idx}. НЕТ ФАЙЛА: {path.name}")
            continue
        started = time.time()
        data = base64.b64encode(path.read_bytes()).decode()
        try:
            added = await get_schedule_from_gpt(UID, f"data:image/jpeg;base64,{data}")
            print(f"{idx}. {path.name[:45]}: +{added} уроков за {round(time.time()-started,1)} с")
        except Exception as exc:  # noqa: BLE001
            print(f"{idx}. {path.name[:45]}: FAIL {type(exc).__name__}: {str(exc)[:90]}")

    items = await get_schedule_items(UID)
    print(f"\nвсего уроков в базе: {len(items)}")
    parts = sch.render_schedule(items)
    print("\n--- вывод в чат ---")
    print("\n".join(parts))


asyncio.run(main())
