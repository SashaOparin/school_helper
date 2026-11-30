import os
import re

import httpx

token = ""
for line in open(".env", encoding="utf-8"):
    if line.startswith("TOKEN="):
        token = line.split("=", 1)[1].strip()

url = f"https://api.telegram.org/bot{token}/getMe"
print("token len:", len(token))

for proxy in (None, "socks5://127.0.0.1:1080", "socks5h://127.0.0.1:1080"):
    try:
        kwargs = {"timeout": 10.0}
        if proxy:
            kwargs["proxy"] = proxy
        with httpx.Client(**kwargs) as client:
            r = client.get(url)
            print(f"{proxy or 'direct'} -> {r.status_code}")
    except Exception as exc:  # noqa: BLE001
        print(f"{proxy or 'direct'} -> FAIL {type(exc).__name__}: {str(exc)[:90]}")
