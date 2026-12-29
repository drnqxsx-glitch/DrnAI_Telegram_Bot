# Drn AI Telegram Admin Console 4.1.43

## UX redesign
- Replace the crowded admin home keyboard with four clear bilingual sections: Users, Finance, AI & Pricing, and Security & System.
- Add focused submenus with concise descriptions and direct links to existing implemented operations.
- Add an in-panel Persian / English toggle; the selection is saved using the existing per-user language preference and applies immediately to the admin dashboard.
- Replace the long recent-user dashboard wall with a compact operational summary (users, activity, requests, pending payments and app sessions).

## Preserved behavior
- Existing user search/profile, wallet adjustment, app-session revocation, subscription management, payment history, finance reports, model pricing, price sync, health, backup and audit workflows remain connected.
- Telegram remains restricted to one-time app pairing and authenticated administrator operations.
- No production deployment or live database mutation.

## Validation
- Added regression tests for compact bilingual navigation, submenu callback routing and session-protected language switching.
