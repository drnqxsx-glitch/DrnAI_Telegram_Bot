# Drn AI Telegram Admin Console 4.1.42

## Added
- Expanded the private, administrator-session-gated console with user directory/search, user profiles, wallet and usage summaries, payment history, finance overview, model pricing/provider usage, app-session security status, and administrator audit history.
- Added audited wallet balance adjustments requiring a signed amount and a reason; deductions cannot take the balance below zero.
- Added per-user app-session revocation.
- Added a persistent administrator audit log for wallet adjustments and app-session revocations.

## Preserved
- The mobile app remains the only user-facing AI product.
- Telegram remains limited to one-time app pairing and authenticated administrator operations.
- Existing wallet transaction ledger, subscription management, billing reconciliation, pricing sync, health checks, and backup workflows remain in place.

## Safety
- No automatic account bans, payment approvals, provider credential changes, destructive restore, or bulk deletion are introduced.
- No live database or Termux deployment is performed by this change.
