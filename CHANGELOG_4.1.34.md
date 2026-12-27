# Drn AI v4.1.34

## Fixes
- Make gateway invoice approval, subscription grant, wallet credit, and subscription activation part of one SQLite transaction.
- Route Android invoice verification through the same atomic payment handler to avoid duplicate credit paths.
- Add backward-compatible Horde job migrations for reserved subscription plan/day and one-time quota refunds.
- Preserve finished Horde jobs on duplicate job IDs; make terminal transitions idempotent.
- Refund paid image quota against its original reservation day and prevent duplicate refunds.
- Keep accepted AI Horde jobs pending after transient polling/network errors instead of treating them as failed.

## Reliability and release
- Add CI push coverage for release branches.
- Update the Termux launcher and Persian installation guide to v4.1.34.
- Add apply_update.sh to copy .env and existing SQLite databases without deleting or overwriting the old installation.
- Increment bot version to 4.1.34 and local API version to 0.1.1.

## Compatibility
- Existing .env values and SQLite databases are retained.
- Existing installation remains untouched; the update runs from a separate release directory.
