from pathlib import Path
import sqlite3

import pytest

from run import resolve_candidate, select_candidate


def make_data_dir(root: Path, name: str, subscription_sql: str | None = None):
    folder = root / name
    folder.mkdir()
    (folder / ".env").write_text("DB_PATH=bot_usage.sqlite3\n", encoding="utf-8")
    db = folder / "bot_usage.sqlite3"
    con = sqlite3.connect(db)
    if subscription_sql:
        con.execute(subscription_sql)
    con.commit()
    con.close()
    return folder


def test_v250_is_preferred_over_legacy_v412(tmp_path):
    make_data_dir(tmp_path, "telegram_ai_bot_v250")
    make_data_dir(
        tmp_path,
        "DrnAI_v4.1.2_Stable",
        """CREATE TABLE subscriptions (
            user_id INTEGER PRIMARY KEY,
            plan TEXT NOT NULL CHECK(plan IN ('free','plus','pro')),
            starts_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            credit_mode TEXT DEFAULT '',
            free_until TEXT DEFAULT ''
        )""",
    )

    selected = select_candidate(tmp_path)
    assert selected[0] == (tmp_path / "telegram_ai_bot_v250").resolve()


def test_legacy_subscription_columns_are_blocked(tmp_path):
    legacy = make_data_dir(
        tmp_path,
        "legacy",
        """CREATE TABLE subscriptions (
            user_id INTEGER PRIMARY KEY,
            plan TEXT NOT NULL CHECK(plan IN ('free','plus','pro')),
            starts_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            credit_mode TEXT DEFAULT '',
            free_until TEXT DEFAULT ''
        )""",
    )

    with pytest.raises(SystemExit, match="credit_mode"):
        resolve_candidate(legacy)


def test_explicit_compatible_data_directory_is_respected(tmp_path):
    selected_dir = make_data_dir(tmp_path, "custom")
    selected = select_candidate(tmp_path, str(selected_dir))
    assert selected[0] == selected_dir.resolve()


def test_no_database_is_created_for_missing_candidate(tmp_path):
    with pytest.raises(SystemExit, match="پیدا نشد"):
        select_candidate(tmp_path)
