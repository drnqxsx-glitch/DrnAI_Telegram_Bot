# Drn AI v4.0.7 Stable

## KayaAI catalog and exact model pricing
- Preserved the v4.0.6 application structure and the fixed user-facing model menus.
- Scans the complete 12-page KayaAI catalog (all advertised model cards) for discovery, but stores token prices only for the four approved text model IDs.
- Stores image pricing separately for the two approved image model IDs. It accepts only explicitly per-image catalog prices; where available, it supplements these with exact successful per-image charges from authenticated KayaAI usage history (at least three samples per model).
- Fetches detail pages only for the six allowlisted models when their catalog cards do not expose a usable price.
- Removes historical non-allowlisted model price rows from the local pricing tables so unrelated catalog models cannot influence billing.
- Uses exact canonical IDs and explicitly declared aliases for usage-history matching; no fuzzy/substring model matching.
- Subscription price calculation checks at least three successful observations for every included model individually, reads up to 2,000 recent usage rows, and uses the maximum observed per-request cost per modality/model group.
- Missing or ambiguous prices fail closed; no estimated model prices are introduced.

## Validation
- `bot.py` passes `py_compile`.
- Existing test files pass Python syntax compilation.
- Focused checks passed for the 4-text/2-image allowlists, explicit per-image price parsing, and exact alias matching.
- Live KayaAI and Telegram API execution was not available in the build environment; confirm the target-model counts in the Termux startup log after installation.
