@echo off
REM Cria o venv, instala dependencias e sobe o sistema em http://localhost:8000
cd /d "%~dp0"

set "PY=python"
where py >nul 2>nul && set "PY=py -3"

%PY% -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
if errorlevel 1 (
  echo Python 3.11+ e necessario. Baixe em https://www.python.org/downloads/
  pause
  exit /b 1
)

if not exist .venv (
  echo ^>^> Criando ambiente virtual .venv...
  %PY% -m venv .venv
)
call .venv\Scripts\activate.bat

echo ^>^> Instalando dependencias...
python -m pip install -q --upgrade pip
python -m pip install -q -r requirements.txt

echo ^>^> Subindo em http://localhost:8000  (Ctrl+C para parar)
start "" cmd /c "timeout /t 3 >nul & start http://localhost:8000"
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
pause
