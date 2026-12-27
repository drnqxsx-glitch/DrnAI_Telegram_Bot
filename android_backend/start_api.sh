#!/data/data/com.termux/files/usr/bin/bash
set -e
PROJECT="$HOME/telegram_ai_bot_v250"
cd "$PROJECT"
source android_backend/.venv/bin/activate
exec uvicorn android_backend.api_server:app --host 127.0.0.1 --port 8765
