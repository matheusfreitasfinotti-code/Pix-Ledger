#!/usr/bin/env bash
# Cria o venv, instala dependências e sobe o sistema em http://localhost:8000
set -e
cd "$(dirname "$0")"

PY=python3
command -v python3 >/dev/null 2>&1 || PY=python
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
  || { echo "Python 3.11+ é necessário."; exit 1; }

if [ ! -d .venv ]; then
  echo ">> Criando ambiente virtual (.venv)..."
  "$PY" -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate

echo ">> Instalando dependências..."
python -m pip install -q --upgrade pip
python -m pip install -q -r requirements.txt

URL="http://localhost:8000"
echo ">> Subindo em $URL (Ctrl+C para parar)"
( sleep 3
  if command -v open >/dev/null 2>&1; then open "$URL"
  elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$URL" >/dev/null 2>&1
  fi ) &

exec python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
