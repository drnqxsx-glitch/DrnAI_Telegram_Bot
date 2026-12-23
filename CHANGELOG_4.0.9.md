# Drn AI v4.0.9 Stable

## KayaAI image model ID correction
- The synchronous `/images/generations` request now uses the regular model ID `google/gemini-3.1-flash-lite-image`, not the catalog's `:batch` variant.
- Both regular and legacy Batch IDs are normalized before synchronous image generation. The Nano Banana 3 Batch variant is normalized as well.
- The user-facing Plus/Pro image model list and entitlement checks use the regular synchronous model IDs.
- Existing saved selections containing the old Lite `:batch` ID are normalized on read, so users do not need to reset their selection.
- Pricing discovery remains separate: the 562-card catalog scan and exact pricing key `google/gemini-3.1-flash-lite-image:batch` are preserved, with the regular ID retained as an exact usage-history alias. No estimated image prices are introduced.

## Validation
- Python syntax compilation passed.
- Offline regression tests cover Batch-to-synchronous ID normalization.
- Live KayaAI image generation was not executed in the build environment; confirm with one real image request after installing.
