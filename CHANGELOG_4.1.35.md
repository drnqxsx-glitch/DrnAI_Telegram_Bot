# DrnAI v4.1.35

## Unified Termux runtime
- Add one `drnai` command to update, test, install, and launch the Telegram bot and local Android Backend together.
- Run Telegram Bot (with its integrated AI Core) and FastAPI Backend as separately managed processes with individual logs and PID files.
- Add status, start, stop, restart, logs, and rollback commands.
- Preserve `.env` and the configured SQLite database; create an online SQLite backup and verify its integrity before upgrades.
- Install dependencies into a release-specific virtual environment.
- Compile both Python entry points and run unit tests before activating a release.
- Preserve the previous release for rollback.

## Versioning
- Telegram bot: 4.1.35
- Local API: 0.1.2

## Architecture note
The AI Core remains integrated into `bot.py`; it is not a separate executable service in this repository version. The local API binds to 127.0.0.1 and shares the bot's configured SQLite database.
