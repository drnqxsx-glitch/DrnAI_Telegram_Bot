#!/data/data/com.termux/files/usr/bin/bash
cd "$(dirname "$0")" || exit 1
command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock
case "${1:-3.9.0}" in
  3.9.0|3.9|390|39|""|run)
    [ -f .env ] || { echo "خطا: .env نیست"; exit 1; }
    [ -f bot.py ] || { echo "خطا: bot.py نیست"; exit 1; }
    exec python bot.py
    ;;
  *)
    echo "نسخه پشتیبانی‌شده: 3.9.0"
    echo "مثال: ./start.sh 3.9.0"
    exit 1
    ;;
esac
