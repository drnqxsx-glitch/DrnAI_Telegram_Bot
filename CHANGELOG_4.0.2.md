# Drn AI 4.0.2

## Paid text chat fixes
- Normalized the paid-tier and Kaya provider callbacks into one paid text-model selection path.
- Explicitly sets text mode and paid tier when entering the Kaya model selector, preventing stale menu state from blocking paid chat selection.
- Sends non-streaming requests explicitly for OpenAI-compatible Kaya endpoints.
- Handles common compatible response shapes (`message.content`, content blocks, `choice.text`, and `output_text`) and reports empty/invalid paid-model responses more clearly.
- Keeps subscription authorization, Plus/Pro model gates, daily quota reservation/refund, and actual-usage billing rules intact.
