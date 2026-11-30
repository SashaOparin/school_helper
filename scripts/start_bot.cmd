@echo off
REM Запуск бота с автовыбором маршрута до api.telegram.org.
REM Teleport/провайдер периодически режут прямой доступ — тогда идём через SOCKS-прокси.

setlocal
cd /d C:\Users\Lenovo\school_helper
set TOKEN_FILE=.env
for /f "tokens=2 delims==" %%a in ('findstr /b "TOKEN=" %TOKEN_FILE%') do set BOT_TOKEN=%%a

echo [1/3] проверяю прямой доступ...
curl -s --noproxy * --max-time 8 -o nul -w "%%{http_code}" "https://api.telegram.org/bot%BOT_TOKEN%/getMe" > "%TEMP%\tg_direct.txt"
set /p DIRECT=<"%TEMP%\tg_direct.txt"

if "%DIRECT%"=="200" (
    echo прямой доступ есть, запускаю без прокси
    set NO_PROXY=api.kimi.ai,api.moonshot.ai,localhost,127.0.0.1
    set HTTP_PROXY=
    set HTTPS_PROXY=
    goto run
)

echo [2/3] прямой недоступен, проверяю прокси 127.0.0.1:18888...
curl -s -x http://127.0.0.1:18888 --max-time 8 -o nul -w "%%{http_code}" "https://api.telegram.org/bot%BOT_TOKEN%/getMe" > "%TEMP%\tg_proxy.txt"
set /p PROXY_CODE=<"%TEMP%\tg_proxy.txt"

if not "%PROXY_CODE%"=="200" (
    echo [3/3] ни прямой доступ, ни прокси не отвечают. Проверьте сеть/VPN.
    pause
    exit /b 1
)

echo прокси работает, запускаю через него
set HTTP_PROXY=http://127.0.0.1:18888
set HTTPS_PROXY=http://127.0.0.1:18888
set NO_PROXY=api.kimi.ai,api.moonshot.ai,localhost,127.0.0.1

:run
echo [3/3] запускаю бота...
.venv\Scripts\python.exe main_tg.py >> logs\bot_tg.log 2>&1
endlocal
