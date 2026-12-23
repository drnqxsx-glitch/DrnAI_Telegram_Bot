# Drn AI v4.0.8 Stable

## KayaAI image usage-price matching
- Preserves the v4.0.7 UI, subscription tiers, six-model allowlist, and complete 12-page / 562-card catalog scan.
- Improves exact image usage-history matching for the two approved Google image model IDs.
- Recognizes documented model-ID field variants (`model`, `model_id`, `modelId`, and nested request/metadata/usage/details fields) while retaining exact ID/alias matching only.
- Reads only explicitly credit-denominated usage fields; it does not reinterpret arbitrary currency-valued `cost` fields as credits.
- Accepts KayaAI's omitted request-type field when the exact allowlisted model ID already establishes modality; explicitly conflicting request types are rejected.
- Accepts successful/neutral terminal status variants when a positive credit charge exists, while rejecting failed, cancelled, pending, queued, and processing rows.
- Applies the same usage-history matching rules to catalog synchronization and live subscription price calculation.
- Still requires at least three real successful usage samples per image model for usage-history-derived subscription pricing. No estimated image price is introduced.

## Validation
- `bot.py` passes `py_compile`.
- Four focused synthetic tests passed: top-level credits, nested credits/model alias, conflicting modality rejection, and failed-state rejection.
- Live KayaAI response schema and actual image charges must be confirmed by the user's next Termux sync log; no live credentials were available during build.
