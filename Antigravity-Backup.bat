@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul 2>&1

set "SCRIPT_DIR=%~dp0"
set "ENTRY=%SCRIPT_DIR%antigravity_backup.py"
set "PYTHON_BIN="

REM 1. Check uv-managed Python installations (e.g. %APPDATA%\uv\python\...)
if exist "%APPDATA%\uv\python" (
    for /d %%D in ("%APPDATA%\uv\python\cpython-3*") do (
        if exist "%%~D\python.exe" (
            "%%~D\python.exe" -c "import sqlite3" >nul 2>&1
            if !errorlevel! equ 0 (
                set "PYTHON_BIN=%%~D\python.exe"
                goto :run
            )
        )
    )
)

REM 2. Check Antigravity bundled Python if present
if exist "%LOCALAPPDATA%\antigravity\python" (
    for /r "%LOCALAPPDATA%\antigravity\python" %%F in (python.exe) do (
        "%%~F" -c "import sqlite3" >nul 2>&1
        if !errorlevel! equ 0 (
            set "PYTHON_BIN=%%~F"
            goto :run
        )
    )
)

REM 3. Check standard Python installations in LocalAppData / Program Files
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
    if exist "%%~D\python.exe" (
        "%%~D\python.exe" -c "import sqlite3" >nul 2>&1
        if !errorlevel! equ 0 (
            set "PYTHON_BIN=%%~D\python.exe"
            goto :run
        )
    )
)

REM 4. Check Windows py launcher
where py >nul 2>&1
if %errorlevel% equ 0 (
    py -3 -c "import sqlite3" >nul 2>&1
    if !errorlevel! equ 0 (
        py -3 "%ENTRY%" %*
        exit /b !errorlevel!
    )
)

REM 5. Check python on PATH (verifying it is not the Microsoft Store stub)
where python >nul 2>&1
if %errorlevel% equ 0 (
    python -c "import sqlite3" >nul 2>&1
    if !errorlevel! equ 0 (
        set "PYTHON_BIN=python"
        goto :run
    )
)

REM 6. Fallback to uv run if uv is installed
if exist "%USERPROFILE%\.local\bin\uv.exe" (
    "%USERPROFILE%\.local\bin\uv.exe" run --no-project python "%ENTRY%" %*
    exit /b %errorlevel%
)

echo [FEHLER] Keine Python 3.9+ Installation gefunden.
echo Bitte installiere Python 3 (https://www.python.org) oder uv.
pause
exit /b 1

:run
"%PYTHON_BIN%" "%ENTRY%" %*
exit /b %errorlevel%
