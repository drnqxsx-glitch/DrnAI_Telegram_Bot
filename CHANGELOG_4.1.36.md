# DrnAI Bot 4.1.36 — Shared AI Core

## Changes
- Replace the duplicated Telegram AI engine in `bot.py` with a compatibility entry point to `android_backend/shared_core.py`.
- Synchronize the shared Core implementation from Android app 4.2.9 / Backend API 5.3.4; Core version is 4.1.39.
- Keep the existing Telegram command handlers and Termux `drnai` process manager entry point.
- Preserve atomic subscription-payment settlement and exactly-once refunds for failed queued image jobs.
- Add SQLite-backed per-model leases so concurrent Telegram and Backend requests cannot ambiguously match KayaAI billing records.
- Bundle Backend API 5.3.4 and make `drnai` launch it on 127.0.0.1:8765 instead of the legacy local API.
- Make Backend API 5.3.4 import `android_backend/shared_core.py` directly, so the app and Telegram bot use the same source module and SQLite database.
- Keep legacy local API 0.1.3 source only for backward compatibility; it is no longer started by `drnai`.
- Keep the legacy local API VIP-chat safeguard in place; paid-chat parity is not enabled until the shared API migration and cross-process billing tests are complete.

## Validation
- Add regression tests proving the bot imports the shared Core and exposes the current subscription prices.
- CI compiles the bot, local API and shared Core, checks shell scripts, and runs offline tests.

## Versions
- Telegram Bot: 4.1.36
- Shared AI Core: 4.1.39
- Legacy local API compatibility layer: 0.1.3
