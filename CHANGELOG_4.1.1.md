# Drn AI v4.1.1 Stable

- Updated every user-facing DeepSeek model label to the full name **DeepSeek V4.1 Flash 1017** in Persian and English menus, descriptions and subscription benefit text. The API model ID remains `deepseek/deepseek-v4.1-flash-1017`.
- Fixed the subscription purchase callback lifecycle: purchase buttons are acknowledged exactly once, show a progress state, and return a visible explanation when verified pricing data is unavailable instead of failing after a duplicate callback answer.
- Added a retry action and a return-to-subscription action when a plan cannot yet be priced.
- Preserved the no-estimated-pricing rule: no invoice is created unless actual KayaAI pricing data is available for all models required by the selected plan.
