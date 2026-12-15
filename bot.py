"""Telegram bot for unique OOP project titles across class sections."""

import asyncio
import json
import logging
import os
import re
from pathlib import Path

import psycopg2
from psycopg2.extras import Json
from google import genai
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger(__name__)

BOT_TOKEN = os.environ["BOT_TOKEN"]
DATABASE_URL = os.environ["DATABASE_URL"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
GEMINI_MODEL = "gemini-decision-1"
GEMINI_DUPLICATE_THRESHOLD = float(os.environ.get("GEMINI_DUPLICATE_THRESHOLD", "0.75"))
GEMINI_CLIENT = genai.Client(api_key=GEMINI_API_KEY, http_options={"api_version": "v1beta"})
ROSTER_PATH = Path(__file__).with_name("section_a_groups.json")
SECTION_A = json.loads(ROSTER_PATH.read_text(encoding="utf-8"))["groups"]
SECTION_B_PATH = Path(__file__).with_name("section_b_students.json")
SECTION_B_IDS = set(json.loads(SECTION_B_PATH.read_text(encoding="utf-8"))["valid_student_ids"])
SECTION_B = {str(number): [] for number in range(1, 13)}
SECTIONS = {"A": SECTION_A, "B": SECTION_B}
MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [[KeyboardButton("📚 All Groups"), KeyboardButton("📊 Status")], [KeyboardButton("📝 Send Title")]],
    resize_keyboard=True,
)


def db_connect():
    url = DATABASE_URL
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    return psycopg2.connect(url)


def init_db():
    with db_connect() as conn, conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS project_groups (
                section TEXT NOT NULL,
                group_number INTEGER NOT NULL,
                member_ids JSONB NOT NULL,
                title TEXT,
                title_key TEXT UNIQUE,
                owner_telegram_id BIGINT,
                PRIMARY KEY (section, group_number)
            )
        """)
        for section, groups in SECTIONS.items():
            for number, members in groups.items():
                cur.execute("""
                    INSERT INTO project_groups (section, group_number, member_ids)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (section, group_number) DO UPDATE SET member_ids = EXCLUDED.member_ids
                """, (section, int(number), Json(members)))


def normalize_title(title: str) -> str:
    return re.sub(r"\s+", " ", title).strip()


def normalize_student_id(value: str) -> str:
    """Accept BDU IDs in any letter case or the seven-digit number alone."""
    value = re.sub(r"\s+", "", value).upper()
    if re.fullmatch(r"\d{7}", value):
        return f"BDU{value}"
    if re.fullmatch(r"BDU\d{7}", value):
        return value
    return value


def title_key(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def gemini_duplicate(candidate: str, existing: list[dict]) -> dict:
    if not existing:
        return {"duplicate": False, "matches": []}
    questions = {
        f"title_{i}": {
            "type": "noul",
            "instructions": (
                f"Does the proposed project title describe substantially the same core software project as accepted title {i + 1}? "
                "Compare project purpose and core functionality, not merely shared generic words. Treat different names, wording, or minor feature changes as duplicates if the central project is the same. "
                "Treat projects as different when their main purpose or core functionality differs."
            ),
            "criteria": {
                "true_description": "Both titles describe the same or substantially the same software project idea.",
                "false_description": "The project ideas have materially different purposes or core functionality.",
            },
        }
        for i in range(len(existing))
    }
    payload = {"proposed_title": candidate, "accepted_titles": existing}
    result = GEMINI_CLIENT.decisions.create(
        model=GEMINI_MODEL,
        input=json.dumps(payload, ensure_ascii=False),
        questions=questions,
    )
    matches = []
    for i, item in enumerate(existing):
        answer = result.answers.get(f"title_{i}")
        if answer and answer.type == "noul" and answer.noul >= GEMINI_DUPLICATE_THRESHOLD:
            # Use stored data for the displayed group/title, not model-generated text.
            matches.append({**item, "similarity_probability": answer.noul})
    return {"duplicate": bool(matches), "matches": matches}


def get_groups(section=None):
    with db_connect() as conn, conn.cursor() as cur:
        if section:
            cur.execute("SELECT section, group_number, title, owner_telegram_id FROM project_groups WHERE section=%s ORDER BY group_number", (section,))
        else:
            cur.execute("SELECT section, group_number, title, owner_telegram_id FROM project_groups ORDER BY section, group_number")
        return cur.fetchall()


def save_title(section: str, number: int, user_id: int, candidate: str, editing=False):
    """Serialize duplicate checks and writes so simultaneous submissions cannot race."""
    candidate = normalize_title(candidate)
    key = title_key(candidate)
    with db_connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(4815162342)")
        cur.execute("SELECT title, owner_telegram_id FROM project_groups WHERE section=%s AND group_number=%s FOR UPDATE", (section, number))
        row = cur.fetchone()
        if not row:
            return "missing", []
        old_title, owner = row
        if editing:
            if owner != user_id:
                return "not_owner", []
        elif old_title:
            return "already_claimed", []

        cur.execute("SELECT section, group_number, title FROM project_groups WHERE title IS NOT NULL AND NOT (section=%s AND group_number=%s) ORDER BY section, group_number", (section, number))
        existing_rows = cur.fetchall()
        existing = [{"section": s, "group_number": n, "title": t} for s, n, t in existing_rows]
        duplicate = gemini_duplicate(candidate, existing)
        if duplicate["duplicate"]:
            return "duplicate", duplicate["matches"]
        cur.execute("UPDATE project_groups SET title=%s, title_key=%s, owner_telegram_id=%s WHERE section=%s AND group_number=%s",
                    (candidate, key, user_id, section, number))
        return "saved", []


def available_groups(section):
    with db_connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT group_number FROM project_groups WHERE section=%s AND title IS NULL ORDER BY group_number", (section,))
        return [str(row[0]) for row in cur.fetchall()]


def owner_groups(user_id):
    with db_connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT section, group_number, title FROM project_groups WHERE owner_telegram_id=%s ORDER BY section, group_number", (user_id,))
        return cur.fetchall()


def clear_title(section: str, number: int, user_id: int):
    """Release a group's accepted title, only for its submitting Telegram user."""
    with db_connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(4815162342)")
        cur.execute("SELECT owner_telegram_id FROM project_groups WHERE section=%s AND group_number=%s FOR UPDATE", (section, number))
        row = cur.fetchone()
        if not row or row[0] != user_id:
            return False
        cur.execute("UPDATE project_groups SET title=NULL, title_key=NULL, owner_telegram_id=NULL WHERE section=%s AND group_number=%s",
                    (section, number))
        return cur.rowcount == 1


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.effective_message.reply_text(
        "Welcome! Use Send Title to register your group's OOP project title. Each group can register one title, and titles are checked across sections.",
        reply_markup=MAIN_KEYBOARD,
    )


async def begin_registration(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Section A", callback_data="section:A"),
                                      InlineKeyboardButton("Section B", callback_data="section:B")]])
    await update.effective_message.reply_text("Which section are you in?", reply_markup=keyboard)


async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    if data.startswith("section:"):
        section = data.split(":", 1)[1]
        if section not in SECTIONS:
            await query.message.reply_text("That section's group list is not available currently.")
            return
        groups = await asyncio.to_thread(available_groups, section)
        if not groups:
            await query.message.reply_text(f"Every group in Section {section} already has a title.")
            return
        context.user_data["section"] = section
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(f"Group {n}", callback_data=f"group:{n}")] for n in groups])
        await query.message.reply_text("Choose your group:", reply_markup=keyboard)
    elif data.startswith("group:"):
        number = data.split(":", 1)[1]
        section = context.user_data.get("section")
        if not section:
            await query.message.reply_text("Start again with Send Title.")
            return
        context.user_data["group"] = int(number)
        context.user_data["state"] = "member_id"
        await query.message.reply_text(f"Enter the student ID of a member of Section {section}, Group {number}:")
    elif data.startswith("edit:"):
        section, number = data.split(":")[1:]
        context.user_data.update(section=section, group=int(number))
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("✏️ Change Title", callback_data=f"title_action:change:{section}:{number}"),
            InlineKeyboardButton("🗑 Delete Title", callback_data=f"title_action:delete:{section}:{number}"),
        ]])
        await query.message.reply_text(f"What would you like to do with Section {section}, Group {number}'s title?", reply_markup=keyboard)
    elif data.startswith("title_action:"):
        _, action, section, number = data.split(":")
        number = int(number)
        context.user_data.update(section=section, group=number)
        if action == "change":
            context.user_data["state"] = "edit_title"
            await query.message.reply_text(f"Send the new title for Section {section}, Group {number}. Your current title stays active unless the new one is accepted.")
        elif action == "delete":
            context.user_data["state"] = "confirm_delete"
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("Yes, delete title", callback_data=f"delete_confirm:{section}:{number}"),
                InlineKeyboardButton("Cancel", callback_data="delete_cancel"),
            ]])
            await query.message.reply_text(f"Delete the title for Section {section}, Group {number}? The title will be cleared and become available to other groups.", reply_markup=keyboard)
    elif data.startswith("delete_confirm:"):
        _, section, number = data.split(":")
        number = int(number)
        deleted = await asyncio.to_thread(clear_title, section, number, query.from_user.id)
        context.user_data.clear()
        if deleted:
            await query.message.reply_text(f"🗑 Title deleted for Section {section}, Group {number}. The group is available for a new title.", reply_markup=MAIN_KEYBOARD)
        else:
            await query.message.reply_text("I couldn't delete that title. Only the account that submitted it can do so.", reply_markup=MAIN_KEYBOARD)
    elif data == "delete_cancel":
        context.user_data.clear()
        await query.message.reply_text("Deletion cancelled. Your title is unchanged.", reply_markup=MAIN_KEYBOARD)


async def all_groups(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = await asyncio.to_thread(get_groups)
    lines = [f"Section {s} — Group {n}: {title}" for s, n, title, _ in rows if title]
    await update.effective_message.reply_text("\n".join(lines) if lines else "No groups have submitted titles yet.", reply_markup=MAIN_KEYBOARD)


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = await asyncio.to_thread(get_groups)
    counts = {s: sum(1 for sec, _, title, _ in rows if sec == s and title) for s in ("A", "B")}
    totals = {section: len(groups) for section, groups in SECTIONS.items()}
    progress = {section: counts[section] / totals[section] if totals[section] else 0 for section in SECTIONS}
    bars = {section: "█" * round(20 * progress[section]) + "░" * (20 - round(20 * progress[section])) for section in SECTIONS}
    await update.effective_message.reply_text(
        "📊 Project Title Status\n\n"
        f"Section A: {counts['A']} / {totals['A']} groups\n[{bars['A']}] {progress['A']:.0%}\n\n"
        f"Section B: {counts['B']} / {totals['B']} groups\n[{bars['B']}] {progress['B']:.0%}",
        reply_markup=MAIN_KEYBOARD,
    )


async def edit_title(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = await asyncio.to_thread(owner_groups, update.effective_user.id)
    if not rows:
        await update.effective_message.reply_text("You don't have a registered title to edit.", reply_markup=MAIN_KEYBOARD)
        return
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(f"Section {s} — Group {n}", callback_data=f"edit:{s}:{n}")] for s, n, _ in rows])
    await update.effective_message.reply_text("Choose the title to edit:", reply_markup=keyboard)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.effective_message.text or "").strip()
    if text == "📝 Send Title":
        await begin_registration(update, context)
        return
    if text == "📚 All Groups":
        await all_groups(update, context)
        return
    if text == "📊 Status":
        await status(update, context)
        return
    state = context.user_data.get("state")
    if state == "member_id":
        section, number = context.user_data["section"], context.user_data["group"]
        student_id = normalize_student_id(text)
        if section == "A":
            valid_id = student_id in SECTIONS[section][str(number)]
            error_message = "That ID is not listed in this group. Check it and try again."
        else:
            valid_id = student_id in SECTION_B_IDS
            error_message = "That ID is not on the Section B student list. Check it and try again."
        if not valid_id:
            await update.effective_message.reply_text(error_message)
            return
        context.user_data["state"] = "title"
        await update.effective_message.reply_text("Enter your proposed OOP project title:")
        return
    if state in ("title", "edit_title"):
        if not 4 <= len(text) <= 180:
            await update.effective_message.reply_text("Please send a title between 4 and 180 characters.")
            return
        editing = state == "edit_title"
        section, number = context.user_data["section"], context.user_data["group"]
        try:
            result, matches = await asyncio.to_thread(save_title, section, number, update.effective_user.id, text, editing)
        except Exception:
            log.exception("Title verification or database operation failed")
            await update.effective_message.reply_text("I couldn't verify this title right now. Your title was not changed; please try again later.")
            return
        if result == "duplicate":
            detail = "\n".join(f"• Section {m['section']} Group {m['group_number']}: {m.get('title', '')}" for m in matches)
            await update.effective_message.reply_text(f"That title is too similar to an existing project:\n{detail}\n\nPlease try a different title.")
            context.user_data["state"] = "edit_title" if editing else "title"
        elif result == "saved":
            context.user_data.clear()
            await update.effective_message.reply_text(f"✅ Title saved for Section {section}, Group {number}: {normalize_title(text)}", reply_markup=MAIN_KEYBOARD)
            await update.effective_message.reply_text("You can edit this title anytime:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✏️ Edit Title", callback_data=f"edit:{section}:{number}")]]))
        elif result == "already_claimed":
            await update.effective_message.reply_text("This group already has a title. Only its original submitter can edit it.", reply_markup=MAIN_KEYBOARD)
        elif result == "not_owner":
            await update.effective_message.reply_text("Only the Telegram account that submitted this title can edit it.", reply_markup=MAIN_KEYBOARD)
        else:
            await update.effective_message.reply_text("I couldn't find that group. Start again with Send Title.", reply_markup=MAIN_KEYBOARD)
        return
    await update.effective_message.reply_text("Choose an option below.", reply_markup=MAIN_KEYBOARD)


def main():
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("edit", edit_title))
    app.add_handler(CallbackQueryHandler(callbacks))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    render_url = os.environ.get("RENDER_EXTERNAL_URL")
    if render_url:
        app.run_webhook(listen="0.0.0.0", port=int(os.environ.get("PORT", "10000")), url_path="webhook",
                        webhook_url=f"{render_url}/webhook", drop_pending_updates=True)
    else:
        app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
