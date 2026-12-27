# DrnAI v4.1.36 — مدیریت یکپارچه Bot و Backend

این نسخه فرمان واحد `drnai` را برای مدیریت ربات تلگرام و Backend محلی حفظ می‌کند؛ موتور هوش مصنوعی اکنون از فایل Core مشترک با اپ اندروید بارگذاری می‌شود.

## نصب یک‌باره فرمان

ابتدا ربات قدیمی را با `Ctrl+C` متوقف کن. سپس در Termux اجرا کن:

```bash
pkg install curl unzip python -y
mkdir -p ~/bin
curl -fL https://raw.githubusercontent.com/drnqxsx-glitch/DrnAI_Telegram_Bot/release/4.1.35/drnai -o ~/bin/drnai
chmod +x ~/bin/drnai
grep -qxF 'export PATH="$HOME/bin:$PATH"' ~/.bashrc || echo 'export PATH="$HOME/bin:$PATH"' >> ~/.bashrc
export PATH="$HOME/bin:$PATH"
```

فایل `.env` باید از نصب قبلی در یکی از مسیرهای شناخته‌شده موجود باشد. فرمان آن را به `~/DrnAI/.env` منتقل می‌کند و مقدار `DB_PATH` را حفظ می‌کند. دیتابیس SQLite پیش از ارتقا با SQLite backup API پشتیبان‌گیری و بررسی سلامت می‌شود.

## اجرای روزمره

```bash
drnai
```

بدون آرگومان، آخرین شاخه `release/x.y.z` را دریافت می‌کند، محیط مجازی اختصاصی می‌سازد، وابستگی‌های Bot و Backend را نصب می‌کند، کدها را کامپایل و تست‌ها را اجرا می‌کند و سپس هر دو سرویس را راه‌اندازی می‌کند.

## دستورات مدیریت

| دستور | عملکرد |
|---|---|
| `drnai` یا `drnai update` | دریافت آخرین انتشار، تست و اجرای هر دو سرویس |
| `drnai start` | اجرای Bot و Backend نصب‌شده |
| `drnai stop` | توقف هر دو سرویس |
| `drnai restart` | راه‌اندازی مجدد هر دو سرویس |
| `drnai status` | نمایش وضعیت و سلامت Backend |
| `drnai logs` | نمایش لاگ هر دو سرویس |
| `drnai logs bot` | لاگ ربات |
| `drnai logs backend` | لاگ Backend |
| `drnai rollback` | بازگشت به انتشار قبلی |

## اجزا

- **Telegram Bot:** پردازش پیام‌ها و دستورات تلگرام.
- **AI Core:** پیاده‌سازی مشترک در `android_backend/shared_core.py`؛ فایل `bot.py` فقط نقطه ورود سازگار با نسخه‌های قبلی است.
- **Backend:** سرویس FastAPI محلی روی `127.0.0.1:8765` (قابل تغییر با `DRNAI_API_PORT`).
- هر دو سرویس از یک فایل `.env` و یک مقدار `DB_PATH` استفاده می‌کنند. نسخه Core باید با نسخه مرجع اپ هماهنگ بماند.
- لاگ‌ها در `~/DrnAI/logs/` و نسخه‌ها در `~/DrnAI/releases/` نگهداری می‌شوند.

## نکات ایمنی

- بار اول، ربات قدیمی را با `Ctrl+C` متوقف کن تا دو نمونه با یک Telegram token اجرا نشوند.
- فایل `.env` محرمانه است و نباید در GitHub قرار بگیرد.
- Backend فقط روی `127.0.0.1` گوش می‌دهد.
- اگر به‌روزرسانی یا تست شکست بخورد، نسخه فعال تغییر نمی‌کند.
- Termux باید اجازه اجرای پس‌زمینه داشته باشد.
