@echo off
REM Локальный SearXNG для поиска в боте.
REM Запуск: двойной клик или scripts\start_searxng.cmd
REM Слушает только 127.0.0.1:8888, наружу не открыт.

set SEARXNG_SETTINGS_PATH=C:\Users\USER\searxng\settings.yml
set PYTHONPATH=C:\Users\USER\searxng;C:\Users\USER\searxng\win_shim
cd /d C:\Users\USER\searxng
.venv\Scripts\python.exe -m searx.webapp
