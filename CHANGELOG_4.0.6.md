# Drn AI v4.0.6 Stable

- Preserved the v4.0.5 project structure and subscription/menu flow.
- Paid text menu is restricted to exactly four approved models: ChatGPT 6 Luna, DeepSeek, ChatGPT 6.3 Astra, and Sonnet 5.5.
- Paid image menu is restricted to exactly two approved models: Nano Banana 2 Lite and Nano Banana 3.
- The full KayaAI catalog is still scanned across all 12 pages for synchronized provider pricing; catalog discovery does not add models to menus or grant Pro access.
- Pro subscription price sampling is restricted to the approved four text and two image models, not arbitrary catalog entries.
- Added regression coverage ensuring unknown synchronized catalog models remain hidden and denied even to Pro users.

## Validation
- Python syntax compilation and ZIP integrity are checked during packaging.
- Live Telegram/API integration and current KayaAI site parsing require runtime network access and must be confirmed on the user's Termux installation.
