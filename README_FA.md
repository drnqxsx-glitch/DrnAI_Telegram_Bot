# Drn AI Bot v4.1.34

ربات تلگرام Drn AI برای اجرا در Termux. این نسخه شامل اصلاحات اتمیک پرداخت، مدیریت سهمیه درخواست‌های تصویر و پایداری پیگیری AI Horde است.

## به‌روزرسانی امن در Termux

> پیش از شروع، ربات فعلی را در پنجره Termux خودش با Ctrl+C متوقف کن. پوشه و فایل‌های نسخه قبلی حذف یا بازنویسی نمی‌شوند.

1. فایل ZIP نسخه را از صفحه انتشار GitHub دریافت و در پوشه Downloads گوشی ذخیره کن.
2. در Termux دسترسی حافظه و ابزار استخراج را آماده کن:

```bash
termux-setup-storage
pkg update -y
pkg install python unzip -y
```

3. سورس ZIP را استخراج کن:

```bash
mkdir -p ~/DrnAI_update
unzip -o ~/storage/downloads/DrnAI_Telegram_Bot-4.1.34.zip -d ~/DrnAI_update
```

4. پوشه‌ای را که فایل bot.py دارد پیدا کن و اسکریپت انتقال امن را اجرا کن. مسیر پیش‌فرض نسخه قبلی در دستور زیر ~/telegram_ai_bot_v250 است؛ اگر پوشه ربات فعلی نام دیگری دارد، همان مسیر را جایگزین کن:

```bash
BOT_FILE="$(find ~/DrnAI_update -maxdepth 3 -type f -name bot.py -print -quit)"
NEW_DIR="$(dirname "$BOT_FILE")"
cd "$NEW_DIR"
chmod +x apply_update.sh
./apply_update.sh "$HOME/telegram_ai_bot_v250"
```

اسکریپت فقط فایل تنظیمات .env و پایگاه‌های داده SQLite را از پوشه قدیمی به پوشه نسخه جدید کپی می‌کند؛ فایل‌های قبلی را حذف نمی‌کند و سپس وابستگی‌ها را نصب و ربات را اجرا می‌کند.

## بررسی نسخه و تست

```bash
python -c "import bot; print(bot.BOT_VERSION)"
python -m unittest discover -s tests -v
```

نسخه مورد انتظار: 4.1.34.

## نکات مهم

- فایل .env محرمانه است؛ آن را در GitHub بارگذاری نکن.
- برای جلوگیری از خراب‌شدن SQLite، پیش از انتقال ربات قدیمی را متوقف کن.
- نسخه قبلی دست‌نخورده باقی می‌ماند و در صورت نیاز می‌توانی به پوشه قبلی برگردی.
- ربات برای اجرا به متغیرهای محیطی و کلیدهای API معتبر موجود در .env نیاز دارد.
- اجرای API محلی اندروید جدا از اجرای ربات تلگرام است.
