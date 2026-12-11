@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
  ".venv\Scripts\python.exe" -c "import telethon, qasync, PySide6.QtWidgets" >nul 2>nul
  if not errorlevel 1 goto launch
)
where uv >nul 2>nul
if errorlevel 1 (
  echo Install uv from https://docs.astral.sh/uv/getting-started/installation/ and run Savegram.cmd again.
  pause
  exit /b 1
)
set "UV_PYTHON_INSTALL_DIR=%CD%\.runtime"
set "UV_CACHE_DIR=%CD%\.cache\uv"
uv sync --locked --python 3.13
if errorlevel 1 (
  pause
  exit /b 1
)
:launch
start "" ".venv\Scripts\pythonw.exe" "%CD%\main.py"
