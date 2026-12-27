from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import uvicorn
from dotenv import dotenv_values, load_dotenv

ROOT = Path(__file__).resolve().parent


def resolve_candidate(path: Path):
    """Resolve an existing data directory without creating or changing its DB."""
    path = path.expanduser()
    env_file = path / ".env"
    if not env_file.is_file():
        return None

    values = dotenv_values(env_file)
    raw_db = str(values.get("DB_PATH") or "bot_usage.sqlite3").strip()
    db_path = Path(raw_db).expanduser()
    if not db_path.is_absolute():
        db_path = path / db_path
    if not db_path.is_file():
        return None

    # Refuse legacy subscription schemas whose extra columns would be lost
    # by the current CHECK-constraint migration.
    try:
        conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='subscriptions'"
            ).fetchone()
            if row and "'go'" not in str(row[0] or "").lower():
                columns = {
                    item[1] for item in conn.execute(
                        "PRAGMA table_info(subscriptions)"
                    ).fetchall()
                }
                supported = {
                    "user_id", "plan", "starts_at", "expires_at", "nsfw_enabled",
                    "nsfw_text_locked", "nsfw_image_locked", "web_search_enabled",
                    "updated_at",
                }
                extra = columns - supported
                if extra:
                    raise SystemExit(
                        "دیتابیس قدیمی دارای ستون‌های اشتراک است که Migration فعلی "
                        f"حفظ نمی‌کند: {', '.join(sorted(extra))}. اجرای سرور متوقف شد."
                    )
        finally:
            conn.close()
    except SystemExit:
        raise
    except sqlite3.Error as exc:
        raise SystemExit(f"بررسی ایمنی دیتابیس ناموفق بود: {exc}") from exc

    return path.resolve(), env_file.resolve(), db_path.resolve()


def select_candidate(home: Path, explicit: str = ""):
    """Prefer the latest v250 data directory; never auto-select legacy v4.1.2."""
    if explicit:
        selected = resolve_candidate(Path(explicit))
        if selected is None:
            raise SystemExit(
                "DRN_DATA_DIR باید پوشه‌ای دارای .env و دیتابیس واقعی باشد. "
                "هیچ دیتابیس جدیدی ساخته نشد."
            )
        return selected

    preferred = resolve_candidate(home / "telegram_ai_bot_v250")
    if preferred:
        return preferred

    candidates = [
        home / "DrnAI_4.1.33",
        home / "DrnAI_4.1.33" / "DrnAI_Android_Termux_4.1.33" / "backend",
        home / "DrnAI_Android_Termux_4.1.33" / "backend",
    ]
    found = []
    for candidate in candidates:
        result = resolve_candidate(candidate)
        if result and all(result[2] != item[2] for item in found):
            found.append(result)

    if len(found) == 1:
        return found[0]
    if len(found) > 1:
        paths = "\\n".join(f" - {item[0]} -> {item[2]}" for item in found)
        raise SystemExit(
            "چند دیتابیس معتبر پیدا شد؛ DRN_DATA_DIR را صریحاً تنظیم کنید:\\n" + paths
        )

    legacy = resolve_candidate(home / "DrnAI_v4.1.2_Stable")
    if legacy:
        raise SystemExit(
            "فقط دیتابیس قدیمی DrnAI_v4.1.2_Stable پیدا شد. انتخاب خودکار مسدود شد "
            "تا ستون‌های قدیمی اشتراک از بین نروند."
        )

    raise SystemExit("پوشه‌ای دارای .env و دیتابیس سازگار پیدا نشد. هیچ دیتابیس جدیدی ساخته نشد.")


def main():
    data_dir, env_file, db_path = select_candidate(
        Path.home(), os.getenv("DRN_DATA_DIR", "").strip()
    )
    load_dotenv(env_file, override=False)
    os.environ["DRN_DATA_DIR"] = str(data_dir)
    os.environ["DRN_ENV_FILE"] = str(env_file)
    os.environ["DB_PATH"] = str(db_path)

    os.chdir(data_dir)
    os.environ.setdefault("DRN_API_HOST", "127.0.0.1")
    os.environ.setdefault("DRN_API_PORT", "8765")

    print("Drn AI API 5.3.4 / Core 4.1.39")
    print(f"Selected existing data directory: {data_dir}")
    print(f"Selected database: {db_path}")
    uvicorn.run(
        "api_server:app",
        host=os.environ["DRN_API_HOST"],
        port=int(os.environ["DRN_API_PORT"]),
        reload=False,
        workers=1,
    )


if __name__ == "__main__":
    main()
