# OOP Project Title Telegram Bot

Telegram bot for recording one unique OOP project title per Software Engineering group. Section A groups are loaded from `section_a_groups.json`. Section B has 12 groups and accepts any ID in `section_b_students.json`, since the group-to-student mapping is not available.

## Configuration

Set `BOT_TOKEN`, `DATABASE_URL`, and `GEMINI_API_KEY` in the hosting service's environment variables. The bot uses Gemini Decision 1 through the Decisions API, with a default duplicate probability threshold of `0.75` (configurable with `GEMINI_DUPLICATE_THRESHOLD`). Never commit credentials.

The bot uses Telegram long polling locally and Render's webhook URL when `RENDER_EXTERNAL_URL` is present. Deploy it as a Docker web service on Render, with Neon PostgreSQL for persistent data.

## Student flow

`Send Title` → choose section → choose an unclaimed group → enter a listed member ID → submit a title. Gemini compares the title against accepted titles across all enabled sections. Duplicate or similar titles are rejected with the existing group and title shown. A successful submitter can edit their group's title; an edit only replaces the old title after the candidate passes checks.

The `All Groups` and `Status` buttons show accepted titles, group number, section, and counts by section. Status shows separate progress bars for both sections. A title owner can change or delete their title; deletion asks for confirmation and releases the title and group.
