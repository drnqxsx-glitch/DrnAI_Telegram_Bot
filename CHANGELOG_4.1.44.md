# Telegram Bot 4.1.44

- Synchronized `android_backend/shared_core.py` with the canonical Drn AI Shared Core 4.2.3 source from the Android/API release branch.
- Bumped the Telegram bot release identifier to 4.1.44.
- Added a regression test that checks bot release and shared-core versions remain synchronized.
- Existing database location, schema, and user records are not migrated or replaced by this release.
