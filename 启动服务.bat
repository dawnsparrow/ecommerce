@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not defined UV_PROJECT_ENVIRONMENT set "UV_PROJECT_ENVIRONMENT=%~dp0\.venv"
if exist "%UV_PROJECT_ENVIRONMENT%\Scripts\python.exe" (
    "%UV_PROJECT_ENVIRONMENT%\Scripts\python.exe" -c "import ctypes; k=ctypes.windll.kernel32; h=k.GetStdHandle(-10); m=ctypes.c_uint32(); k.GetConsoleMode(h,ctypes.byref(m)) and k.SetConsoleMode(h,(m.value&~0x0040)|0x0080)" >nul 2>&1
)
echo Starting service ... open http://127.0.0.1:8010/docs after it is up.
echo Close this window to stop the service.
echo.
uv run uvicorn app.main:app --port 8010
echo.
echo Service stopped (see the message above). Press any key to close.
pause >nul
