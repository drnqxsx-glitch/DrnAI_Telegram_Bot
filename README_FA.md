# Drn AI 3.8.2

## تنظیمات اختیاری جدید در `.env`
- `BACKUP_PASSWORD=...` : بک‌آپی که به تلگرام ارسال می‌شود رمزگذاری می‌شود (نیاز: `pkg install openssl-tool`).
- `KEEP_HISTORY=0` : تاریخچه گفت‌وگو ذخیره نشود.

## باز کردن بک‌آپ رمزگذاری‌شده
    openssl enc -d -aes-256-cbc -pbkdf2 -in FILE.sqlite3.enc -out FILE.sqlite3
رمز همان `BACKUP_PASSWORD` است. اگر آن را گم کنی، فایل باز نمی‌شود.

بک‌آپ‌های داخل پوشه `backups` روی گوشی رمزگذاری نمی‌شوند. تاریخچه گفت‌وگو داخل بک‌آپ نیست.

## تست
    python -m unittest discover tests
