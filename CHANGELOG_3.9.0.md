# Drn AI 3.9.0 — Monthly subscriptions

- Replaced the customer-facing token wallet entry point with monthly Plus/Pro subscriptions. Legacy wallet and payment history tables are preserved for migration/audit; they are no longer used for subscription access.
- Free: 15 text messages/day and 1 image/day. Plus: 50 text messages/day and 5 images/day. Pro: 150 text messages/day and 15 images/day.
- Quotas apply across provider choices and reset on the existing Tehran-day boundary. Failed subscription requests release reserved quota.
- No per-message input/output token cap is imposed by the subscription system.
- Plus text models: ChatGPT 6 Luna and DeepSeek V4.1 Flash 1017. Pro adds ChatGPT 6.3 Astra and Sonnet 5.5.
- Plus image model: Nano Banana 2 Lite (`google/gemini-3.1-flash-lite-image:batch`). Pro adds Nano Banana 3.
- Other curated paid models are visibly marked Pro-only on Plus and are rejected server-side when not entitled.
- NSFW lock defaults ON. Plus/Pro can toggle it. Prompt keyword checks are applied to text and image inputs and text outputs; provider-side output safety flags are enforced where supplied; AI Horde censorship is enabled while locked.
- Subscription pricing uses successful KayaAI usage-history credits, the verified live credit/IRR conversion, the highest observed successful request cost per eligible model, daily request quotas, a 30-day term, and 25% gross margin. If required model/image samples or verified FX are missing, purchase pricing fails closed; no static or estimated fallback is used.
- Payment approval activates a 30-day subscription. Renewing the same plan extends its expiry; upgrading from Plus to Pro takes effect immediately.
- Startup scripts now report version 3.9.0.
