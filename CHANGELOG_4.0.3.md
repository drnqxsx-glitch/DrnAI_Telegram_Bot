# Drn AI 4.0.3

## Paid text menu hotfix
- Fixed Telegram `BadRequest: Text is too long` when opening the paid KayaAI text-model menu.
- Paid model descriptions are now shown page-by-page, matching the paginated model keyboard.
- Each page is kept below Telegram's message length limit with a safety margin.
- Pagination now updates both the model description text and its keyboard.
- Preserves existing subscription checks, model access gates, and billing logic.
