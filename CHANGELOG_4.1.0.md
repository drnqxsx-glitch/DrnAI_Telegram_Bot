# Drn AI v4.1.0 Stable

- Disabled Telegram callback alert overlays throughout the bot (`show_alert=True` removed).
- Subscription model selection now displays an in-chat upgrade message naming the exact required tier: Plus models require Plus (or Pro); Pro models require Pro.
- Pro subscribers can select approved Plus and Pro models without subscription warnings.
- Renamed the image model `google/gemini-3.1-flash-lite-image` in the UI and documentation to **Gemini 3.1 Flash Lite Image**, matching its actual API model ID.
- Preserved the regular synchronous image-generation model IDs and the separate Batch catalog/pricing aliases.
