# Project instructions

Read architecture-decisions.md before making changes.

## Current progress
- Scraper implemented.
- 403 Markdown articles generated in articles/.
- Next task is incremental synchronization.

## Engineering constraints
- Python and Gemini File Search.
- Use custom_metadata as synchronization state.
- No PostgreSQL or additional database.
- Structure-aware chunking under 450 words.
- Provider chunk limit of 512 words, zero overlap.
- Upload replacements before deleting old documents.
- Preserve existing working code.
- Prioritize the eight-hour assignment deadline.
- Never commit secrets.