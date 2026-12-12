#!/bin/bash
# Double-click to start Clip Cutter. Close this window to quit.
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
if ! command -v ffmpeg >/dev/null; then
  echo "Clip Cutter needs ffmpeg. Install it with:  brew install ffmpeg"; read -n1 -p "Press any key to close."; exit 1
fi
if [ ! -x .venv/bin/python ]; then
  PY=""
  for c in python3.12 python3.13 python3.11 python3; do
    if command -v $c >/dev/null && $c -c 'import sys; sys.exit(0 if (3,10)<=sys.version_info[:2]<=(3,13) else 1)' 2>/dev/null; then PY=$c; break; fi
  done
  if [ -z "$PY" ]; then echo "Clip Cutter needs Python 3.10–3.13."; read -n1 -p "Press any key to close."; exit 1; fi
  echo "First run: setting up (about a minute)…"
  $PY -m venv .venv && .venv/bin/pip install -q --upgrade pip && .venv/bin/pip install -q -r requirements.txt || { echo "Setup failed."; rm -rf .venv; read -n1 -p "Press any key to close."; exit 1; }
fi
exec .venv/bin/python app.py "$@"
