@echo off
REM Запуск бота в видимом окне (лог печатается прямо здесь).
REM Закрытие окна останавливает бота. Фоновый вариант: scripts\start_bot.cmd
title School Helper bot
cd /d C:\Users\Lenovo\school_helper
set BOT_PROXY=socks5://127.0.0.1:1080
set NO_PROXY=api.kimi.ai,api.moonshot.ai,localhost,127.0.0.1
.venv\Scripts\python.exe main_tg.py
pause
