#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

NEW_DIR="$(cd "$(dirname "$0")" && pwd)"
OLD_DIR="${1:-$HOME/telegram_ai_bot_v250}"

if [ ! -d "$OLD_DIR" ]; then
  echo "خطا: پوشه نسخه قبلی پیدا نشد: $OLD_DIR"
  echo "مسیر درست پوشه DrnAI قبلی را به‌عنوان آرگومان بده."
  exit 1
fi
if [ ! -f "$OLD_DIR/.env" ]; then
  echo "خطا: فایل .env در پوشه قبلی پیدا نشد؛ برای جلوگیری از اجرای بدون تنظیمات متوقف شد."
  exit 1
fi
if [ ! -f "$NEW_DIR/bot.py" ] || [ ! -f "$NEW_DIR/requirements.txt" ]; then
  echo "خطا: سورس نسخه جدید ناقص است."
  exit 1
fi

cp -f "$OLD_DIR/.env" "$NEW_DIR/.env"
shopt -s nullglob
db_files=("$OLD_DIR"/*.sqlite3 "$OLD_DIR"/*.sqlite "$OLD_DIR"/*.db)
for file in "${db_files[@]}"; do
  cp -n "$file" "$NEW_DIR/"
done
shopt -u nullglob

cd "$NEW_DIR"
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
echo "Drn AI v4.1.34 آماده اجراست."
exec python bot.py
