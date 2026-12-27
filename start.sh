#!/data/data/com.termux/files/usr/bin/bash
cd "$(dirname "$0")" || exit 1
command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock

case "${1:-4.1.33}" in
  4.1.33|4.1|4133|3.9.0|3.9|390|3.8.5|3.8|385|384|381|38|""|run)
    [ -f .env ] || { echo "خطا: .env نیست"; exit 1; }
    [ -f bot.py ] || { echo "خطا: bot.py نیست"; exit 1; }
    exec python bot.py
    ;;
  *)
    echo "نسخه فعلی: 4.1.33"
    echo "مثال: ./start.sh 4.1.33"
    exit 1
    ;;
esac
