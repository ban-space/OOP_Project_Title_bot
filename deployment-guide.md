# Deployment guide

## Services

- Bot: Render Web Service, Docker runtime
- Database: Neon PostgreSQL
- Title similarity check: Google Gemini API
- Source: private GitHub repository

## Environment variables

Configure these in Render's Environment tab:

| Variable | Value |
|---|---|
| `BOT_TOKEN` | Token created with Telegram @BotFather |
| `DATABASE_URL` | Neon PostgreSQL connection string, including SSL mode |
| `GEMINI_API_KEY` | Key from Google AI Studio |
| `GEMINI_DUPLICATE_THRESHOLD` | Optional; default `0.75`, probability at which a title match is rejected |

Keep the keys out of the repository. Section A's groups are bundled in `section_a_groups.json`. Section B has 12 groups and its list of valid student IDs is bundled in `section_b_students.json`; because its group assignments are unknown, any valid Section B ID is accepted for any of its groups.

## Render setup

1. Push this folder to a private GitHub repository.
2. In Render, create a Web Service connected to that repository.
3. Select Docker as the runtime and use the repository root as the service root directory.
4. Add the environment variables above and deploy.
5. Check logs for startup errors, then message the bot with `/start`.

The app uses Render's `RENDER_EXTERNAL_URL` to start Telegram webhook mode; local runs use polling. PostgreSQL is the source of truth. Gemini Decision 1 compares each proposed title against accepted titles with one yes/no question per title. Matches at or above the configured probability threshold are rejected. Checks are serialized with title writes so concurrent submissions are checked against the latest accepted titles. A title owner can edit or delete their title; confirmed deletion frees the group and title. If Gemini or the database is unavailable, the bot keeps the title unchanged and asks the user to retry.
