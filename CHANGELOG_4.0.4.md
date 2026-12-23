# Drn AI 4.0.4 Stable

## Paid text model access
- Plus users can select only ChatGPT 6 Luna and DeepSeek.
- Pro users can select the complete Plus model set plus ChatGPT 6.3 Astra and Sonnet 5.5.
- Removed dynamic expansion from the synchronized KayaAI catalog; unrequested text models are no longer listed.
- Enforced the same four-model allowlist at selection/runtime authorization, not only in the UI.
- Legacy saved model IDs outside the allowlist fall back to ChatGPT 6 Luna.
- Pro retains Plus image-model access through the existing Pro image allowlist inheritance.

## Validation
- Python syntax compilation: passed.
- ZIP integrity: verified after packaging.
- Full Telegram runtime/integration tests: not run in this build environment.
