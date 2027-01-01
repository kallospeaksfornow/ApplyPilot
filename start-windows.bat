@echo off
rem Double-click this file to open ApplyPilot. The first start installs it, which takes a few minutes.
cd /d "%~dp0"

if exist .venv\Scripts\python.exe goto install
set "PY="
for %%V in (3.13 3.12 3.11) do if not defined PY py -%%V -c "" >nul 2>&1 && set "PY=py -%%V"
if not defined PY python -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>&1 && set "PY=python"
if not defined PY (
  echo ApplyPilot needs Python 3.11 or newer. Install it from https://www.python.org/downloads/
  echo Tick "Add python.exe to PATH" while installing, then open this file again.
  goto failed
)
%PY% -m venv .venv || goto failed

:install
fc /b pyproject.toml .venv\installed.toml >nul 2>&1 && goto run
echo Installing ApplyPilot. This takes a few minutes.
.venv\Scripts\python -m pip install -q --upgrade pip || goto failed
.venv\Scripts\python -m pip install -q -e . || goto failed
.venv\Scripts\python -m pip install -q --no-deps python-jobspy || goto failed
.venv\Scripts\python -m pip install -q pydantic tls-client requests markdownify regex curl_cffi || goto failed
.venv\Scripts\python -m playwright install chromium || goto failed
copy /y pyproject.toml .venv\installed.toml >nul

:run
.venv\Scripts\python -m applypilot ui %*
if errorlevel 1 goto failed
exit /b 0

:failed
echo.
echo Something went wrong. The lines above say what.
pause
exit /b 1
