@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 多平台分屏

where python >nul 2>nul
if %errorlevel%==0 (
    python multi_live.py
    goto end
)

set "PY=C:\Users\Lenovo\.workbuddy\binaries\python\versions\3.13.12\python.exe"
if exist "%PY%" (
    "%PY%" multi_live.py
    goto end
)

echo.
echo 没找到 Python。装一个 Python 3 再双击这个文件。
echo.
pause

:end
