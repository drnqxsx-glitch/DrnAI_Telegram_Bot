# Drn AI 4.0.1

## Admin subscription management
- Added a paginated subscription-management entry to the authenticated admin panel.
- Admin can inspect each tracked user's Telegram ID, username, active plan, and expiry date.
- Admin can grant Plus or Pro for 30 or 90 days.
- Admin can revoke an upgrade and return the user to Free, or fully cancel the subscription.
- Every admin change is recorded in `subscription_admin_events` with admin ID, user ID, action, previous plan, new plan, and timestamp.
- The affected user receives a private Telegram notification after each change. The admin is informed if Telegram cannot deliver it.
- Existing subscription, payment, wallet-history, and usage tables are preserved.
