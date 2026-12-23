#!/data/data/com.termux/files/usr/bin/bash
# Termux launcher — Drn AI
cd "$(dirname "$0")" || exit 1
command -v termux-wake-lock >/dev/null 2>&1 && termux-wake-lock

while true; do
  clear
  echo "======================================"
  echo "         DRN AI — TERMUX MENU"
  echo "======================================"
  echo "  3.9.0   اجرای ربات (نسخه فعلی)"
  echo "  1       نصب / به‌روزرسانی کتابخانه‌ها"
  echo "  s       همگام‌سازی قیمت (نیاز به ربات روشن)"
  echo "  0       خروج"
  echo "--------------------------------------"
  echo "  مسیر: $(pwd)"
  if [ -f bot.py ]; then
    ver=$(grep -o 'BOT_VERSION *= *"[^"]*"' bot.py 2>/dev/null | head -1 | sed 's/.*"\([^"]*\)".*/\1/')
    echo "  bot.py: پیدا شد  |  نسخه داخل فایل: ${ver:-نامشخص}"
  else
    echo "  bot.py: پیدا نشد!"
  fi
  if [ -f .env ]; then
    echo "  .env:   پیدا شد"
  else
    echo "  .env:   نیست — از پوشه قبلی کپی کن"
  fi
  echo "--------------------------------------"
  read -r -p "انتخاب: " choice

  case "$choice" in
    3.9.0|3.9|390|39|run|r)
      if [ ! -f ".env" ]; then
        echo "خطا: فایل .env پیدا نشد."
        read -r -p "Enter بزن..." _
        continue
      fi
      if [ ! -f "bot.py" ]; then
        echo "خطا: bot.py پیدا نشد."
        read -r -p "Enter بزن..." _
        continue
      fi
      echo "در حال اجرای Drn AI..."
      python bot.py
      echo
      read -r -p "ربات متوقف شد. Enter برای بازگشت به منو..." _
      ;;
    1)
      if [ ! -f requirements.txt ]; then
        cat > requirements.txt << 'REQ'
python-telegram-bot>=21,<23
httpx>=0.27
python-dotenv>=1.0
REQ
      fi
      python -m pip install -r requirements.txt
      echo
      read -r -p "Enter برای بازگشت..." _
      ;;
    s|S)
      echo "این گزینه فقط یادآوری است: داخل تلگرام با اکانت ادمین بزن:"
      echo "  /syncprices"
      echo "  /health"
      read -r -p "Enter..." _
      ;;
    0|q|Q)
      exit 0
      ;;
    *)
      echo "گزینه نامعتبر. برای اجرا بنویس: 3.9.0"
      sleep 1
      ;;
  esac
done
