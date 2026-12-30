from __future__ import annotations
"""
bot.py — smuHBLogs Telegram Bot
Handball team attendance tracker for SMU.

Commands
───────
Public (anyone can DM the bot):
  /start               — welcome + status (deep link ?start=acceptic opens the IC accept card)
  /help                — command list for your role
  /guide               — plain-language "how this bot works"
  /attendance                           ← pick from next 7 sheet sessions; view attendance
  /attendancepos                        ← same picker, grouped by position
  /acceptic            — accept a pending IC handover (confirm button)

IC-only:
  /week                                 ← this week's trainings as one card: toggle, preview, Send → confirm
  /settings                             ← when (weekly/day-before/off), ask-first vs auto, format, where to send
  /cancel                               ← pick a date → confirm cancel (or restore); /clear does the same
  /blast                                ← pick session → type → confirm, then send now
  /training [DD/MM/YYYY] [venue] [time] ← optional: manually create training
  /sheetattendance [DD/MM/YYYY]         ← pull attendance for a specific date
  /reminderchat [@channel | -100id]     ← set the team chat (or use /settings → Send to → pick)
  /alias [sheet_name] as [display_name] ← map sheet name to display name
  /unalias [sheet_name]                 ← remove a name alias
  /handover @username                   ← confirm, then share the accept link
  /listic

Master-only (main IC):
  /admin                                ← panel: activity log, manage ICs, times, sheet check
  /logs                                 ← activity log
  /addic @username                      ← add an IC without removing the others
  /settime card|post|heads HH:MM        ← custom job times
  /removeic @username
"""

import os
import re
import json
import time
import logging
import html as _html
from datetime import datetime, date, timedelta
from typing import Optional
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
load_dotenv()
from telegram import (
    Update, ReplyKeyboardMarkup, KeyboardButton, KeyboardButtonRequestChat,
    InlineKeyboardButton, InlineKeyboardMarkup, BotCommand, BotCommandScopeChat, BotCommandScopeDefault,
)
from telegram.error import BadRequest
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, MessageHandler, filters, ContextTypes

import database as db
from health import start_health_server

# ──────────────────────────────────────────────────────────────
# CONFIG
# ──────────────────────────────────────────────────────────────

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

MASTER_ID    = int(os.getenv("MASTER_ID", "605114234"))
BOT_TOKEN    = os.getenv("BOT_TOKEN", "")
SHEET_ID             = os.getenv("SHEET_ID", "1BRUb3Kr0eF1xC1FYN59I0C-XyFbQgWPeoWngzHgU88s")
SHEET_NAME           = os.getenv("SHEET_NAME", "Jan - Dec 2026")
SHEET_POSITIONS_NAME = os.getenv("SHEET_POSNAME", "Positions")
SHEET_CREDS          = os.getenv("SHEET_CREDS", "service_account.json")
ATTENDANCE_PICKER_SESSION_LIMIT = 7

SGT = ZoneInfo("Asia/Singapore")


def _parse_hhmm(env_key: str, default: str) -> tuple[int, int]:
    """Read an HH:MM (24h) time from the environment, failing fast if invalid."""
    raw = os.getenv(env_key, default)
    try:
        hour, minute = (int(p) for p in raw.split(":"))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError
    except ValueError:
        raise RuntimeError(f"{env_key} must be HH:MM (24h), got {raw!r}")
    return hour, minute


# Default job times (SGT). These are only defaults — the main IC can change
# them in-bot (/admin → Times), which stores them in the settings table.
ATTENDANCE_POST_HOUR, ATTENDANCE_POST_MINUTE = _parse_hhmm("ATTENDANCE_POST_TIME", "15:00")
IC_REMINDER_HOUR, IC_REMINDER_MINUTE         = _parse_hhmm("IC_REMINDER_TIME", "09:00")
WEEKLY_HOUR, WEEKLY_MINUTE                   = _parse_hhmm("WEEKLY_POST_TIME", "12:00")
AUTO_POST_SKIP_KEY = "auto_post_skip_for"  # settings key: date an IC said "No" to the auto-post
DAILY_DONE_KEY     = "daily_checked_for"   # settings key: date the day-before post was evaluated
IC_REMINDER_KEY    = "ic_reminder_sent_for"
WEEKLY_DONE_KEY    = "weekly_prompted_for"  # settings key: week (start YYYYMMDD) the Sunday job ran for

# ── Runtime settings (settings table; changed with buttons in /settings and /admin) ──
SET_SCHEDULE   = "schedule_mode"        # weekly | daily | off
SET_SEND_MODE  = "send_mode"            # ask (confirm button) | auto
SET_FORMAT     = "msg_format"           # norm | pos
SET_DEST       = "dest"                 # group (team chat) | dm (DM with the bot)
SET_DEST_DM    = "dest_dm_user"         # whose DM, for automatic sends in dm mode
SET_CHAT_TITLE = "reminder_chat_title"
SET_WEEK_DAY   = "weekly_day"           # 0=Mon … 6=Sun
SET_WEEK_TIME  = "weekly_time"
SET_POST_TIME  = "daily_post_time"
SET_HEADS_TIME = "ic_reminder_time"

_DEFAULTS = {
    SET_SCHEDULE:   "weekly",
    SET_SEND_MODE:  "ask",
    SET_FORMAT:     "norm",
    SET_DEST:       "group",
    SET_WEEK_DAY:   "6",
    SET_WEEK_TIME:  f"{WEEKLY_HOUR:02d}:{WEEKLY_MINUTE:02d}",
    SET_POST_TIME:  f"{ATTENDANCE_POST_HOUR:02d}:{ATTENDANCE_POST_MINUTE:02d}",
    SET_HEADS_TIME: f"{IC_REMINDER_HOUR:02d}:{IC_REMINDER_MINUTE:02d}",
}
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is not set.")

# Google Sheets integration (optional — only active when SHEET_ID is set)
_sheets_enabled = bool(SHEET_ID and SHEET_CREDS)
if _sheets_enabled:
    import sheets as _sheets
    logger.info("Google Sheets integration enabled (sheet %s; year tabs auto-detected, fallback %r)", SHEET_ID, SHEET_NAME)
else:
    _sheets = None  # type: ignore

# ──────────────────────────────────────────────────────────────
# PARSE HELPERS
# ──────────────────────────────────────────────────────────────

# Map nicknames → canonical DB names to prevent double-counting.
# Add entries here whenever a short name causes a duplicate holder.
NAME_ALIASES: dict[str, str] = {
    "ally": "allison",
    "sera": "seraphina",
}


def resolve_name(name: str) -> str:
    """Return the canonical name for a nickname, or the name itself if not aliased."""
    return NAME_ALIASES.get(name.lower().strip(), name.lower().strip())


def parse_attendance_text(text: str) -> list[tuple[str, str, str | None]]:
    """
    Parse an attendance message into [(name, status, late_time), ...].

    Handles:
      Ruhan (late, 9)   → ('ruhan', 'late', '9')
      Ally              → ('ally', 'present', None)

    Skips metadata lines (Attendance for..., Venue:, Reporting time:, dashes).
    """
    attendees = []
    skip_prefixes = ("attendance", "venue:", "reporting time:", "time:", "location:", "-", "/")
    for raw_line in text.strip().splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if any(line.lower().startswith(kw) for kw in skip_prefixes):
            continue
        # Late pattern: "Ruhan (late, 9)" or "Ruhan (late 9pm)"
        late_m = re.match(r"^([A-Za-z]+)\s*\(late[,\s]+([^\)]+)\)", line, re.IGNORECASE)
        if late_m:
            attendees.append((late_m.group(1), "late", late_m.group(2).strip()))
            continue
        # Regular name — grab the first word (handles "Ally 🏐" etc.)
        name_m = re.match(r"^([A-Za-z]+)", line)
        if name_m:
            attendees.append((name_m.group(1), "present", None))
    return attendees


def parse_attendance_forward(text: str):
    """
    Detect and parse a forwarded attendance message like:
        Attendance 18/03/26
        name1
        name2
        Location: MPSH
        Time: 745PM

    Returns (date_str, venue, time_str, attendees) or None if not recognised.
    date_str is in DD/MM/YYYY format.
    """
    lines = text.strip().splitlines()
    if not lines:
        return None

    # First non-empty line must be "Attendance DD/MM/YY[YY]"
    first = lines[0].strip()
    date_m = re.match(
        r"^Attendance\s+(\d{1,2})[/\-](\d{1,2})[/\-](\d{2,4})",
        first, re.IGNORECASE,
    )
    if not date_m:
        return None

    day, month, year = date_m.group(1), date_m.group(2), date_m.group(3)
    if len(year) == 2:
        year = "20" + year
    date_str = f"{day.zfill(2)}/{month.zfill(2)}/{year}"

    venue, time_str = None, None
    for line in lines[1:]:
        line = line.strip()
        loc_m = re.match(r"^Location:\s*(.+)", line, re.IGNORECASE)
        if loc_m:
            venue = loc_m.group(1).strip()
            continue
        time_m = re.match(r"^Time:\s*(.+)", line, re.IGNORECASE)
        if time_m:
            time_str = time_m.group(1).strip()

    if not venue or not time_str:
        return None

    attendees = parse_attendance_text(text)
    return date_str, venue, time_str, attendees


# ──────────────────────────────────────────────────────────────
# ACCESS DECORATORS
# ──────────────────────────────────────────────────────────────

def ic_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not db.is_ic_or_master(update.effective_user.id):
            await update.message.reply_text("🔒 IC or master access required.")
            return
        return await func(update, context)
    wrapper.__name__ = func.__name__
    return wrapper


def master_only(func):
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if db.get_role(update.effective_user.id) != "master":
            await update.message.reply_text("🔒 Master access required.")
            return
        return await func(update, context)
    wrapper.__name__ = func.__name__
    return wrapper



# ──────────────────────────────────────────────────────────────
# PUBLIC COMMANDS
# ──────────────────────────────────────────────────────────────

def _ic_keyboard(role: Optional[str]) -> ReplyKeyboardMarkup:
    """Bottom-of-screen shortcut buttons for each role."""
    if role in ("ic", "master"):
        rows = [["/week", "/settings"], ["/cancel", "/blast"], ["/guide", "/help"]]
        if role == "master":
            rows.append(["/admin"])
    else:
        rows = [["/attendance", "/attendancepos"], ["/guide", "/help"]]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Deep link from /handover: t.me/<bot>?start=acceptic
    if context.args and context.args[0] == "acceptic":
        await _send_accept_card(update)
        return

    role  = db.get_role(update.effective_user.id) or "viewer"
    badge = {"master": "👑 Main IC", "ic": "🔑 IC", "viewer": "👁 Viewer"}.get(role, role)
    is_ic = role in ("ic", "master")

    lines = [f"<b>smuHBLogs</b> — {badge}", ""]

    if is_ic:
        lines.append(f"<b>Next automatic step:</b> {escape(_next_auto_text())}")
        if _cfg(SET_DEST) == "group" and not _default_reminder_chat():
            lines.append("⚠️ No team chat set yet — open /settings → 📍 Send to.")
        lines += [
            "",
            "📅 /week — this week's attendance (send it now)",
            "⚙️ /settings — when, where &amp; which format",
            "🚫 /cancel — cancel (or restore) a training",
            "📤 /blast — send one training's attendance now",
            "📘 /guide — how this bot works",
        ]
        if role == "master":
            lines.append("👑 /admin — activity log, ICs &amp; times (only you)")
    else:
        lines += [
            "Hi! I post the handball training attendance from the team sheet.\n",
            "✅ /attendance — view attendance for an upcoming session",
            "🧩 /attendancepos — attendance grouped by position",
            "📘 /guide — how this bot works",
        ]

    await update.message.reply_text(
        "\n".join(lines), parse_mode="HTML", reply_markup=_ic_keyboard(role),
    )


async def cmd_help(update: Update, _context: ContextTypes.DEFAULT_TYPE):
    role  = db.get_role(update.effective_user.id) or "viewer"
    is_ic = role in ("ic", "master")

    lines = ["📖 <b>Commands</b>  (new here? try /guide)\n"]
    lines += [
        "<b>Anyone:</b>",
        "/attendance — pick from the next 7 sessions (view attendance)",
        "/attendancepos — same 7-session picker, grouped by position",
        "/acceptic — accept a pending IC handover",
        "/guide — how this bot works",
    ]

    if is_ic:
        lines += [
            "",
            "<b>Training:</b>",
            "/week — this week's trainings in one card: tick, preview, send",
            "/settings — when to send, ask-first or auto, format, where",
            "/cancel — cancel or restore a training (with confirm)",
            "/blast — send one training's attendance now (with confirm)",
            "/sheetattendance [DD/MM/YYYY] — full breakdown for a date",
            "/training [DD/MM/YYYY] [venue] [time] — manually create a session",
            "/reminderchat [@channel?] — set the team chat (or use /settings)",
            "",
            "<b>Admin:</b>",
            "/alias [sheet_name] as [display_name] — map a sheet name to a display name",
            "/unalias [sheet_name] — remove a name alias",
            "/handover @username — hand over IC role (they tap a link to accept)",
            "/listic — list who has IC/master access",
        ]
        if role == "master":
            lines += [
                "",
                "<b>Main IC only:</b>",
                "/admin — activity log, manage ICs, times, sheet check",
                "/logs — activity log",
                "/addic @username — add an IC (keeps the others)",
                "/settime card|post|heads HH:MM — custom job time",
                "/removeic @username — revoke IC access",
            ]

    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_guide(update: Update, _context: ContextTypes.DEFAULT_TYPE):
    """Plain-language explanation of how the bot works, using live settings."""
    day   = WEEKDAYS[int(_cfg(SET_WEEK_DAY))]
    wtime = _hhmm(SET_WEEK_TIME)
    lines = [
        "📘 <b>How this bot works</b>",
        "",
        "<b>1. The Google Sheet is the boss.</b> Each date column = a training. "
        "Hide a column → no training that day. People fill in 1 / 0 / tbc as usual.",
        "",
        f"<b>2. Every {day} at {wtime}</b> I DM the ICs one card listing next week's trainings. "
        "Tap a training to include ✅ or skip ⬜ it, tap 👀 Preview to check, then "
        "📤 Send → ✅ Yes. I post <b>one attendance message per training</b>.",
        "",
        "<b>3. You choose</b> (in /settings): weekly card vs. the day before each training, "
        "ask-first vs. fully automatic, normal list vs. by position, and whether it goes "
        "to the team group/channel or to your DM with me (so you can forward it yourself).",
        "",
        "<b>4. Training cancelled?</b> /cancel → pick the date → confirm. It's skipped "
        "everywhere. Tap it again in /cancel to restore. (Hiding the sheet column works too.)",
        "",
        "<b>5. Need one right now?</b> /blast → pick the training → pick the format → confirm.",
        "",
        "<b>6. New IC?</b> /handover @username → send them the link I give you → they tap ✅ Accept.",
        "",
        f"<i>Right now:</i> {escape(_next_auto_text())}",
    ]
    await update.effective_message.reply_text(
        "\n".join(lines), parse_mode="HTML", disable_web_page_preview=True,
    )


# ──────────────────────────────────────────────────────────────
# IC — TRAINING WORKFLOW
# ──────────────────────────────────────────────────────────────

@ic_only
async def cmd_training(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) < 3:
        await update.message.reply_text(
            "Usage: `/training [DD/MM/YYYY] [venue] [time]`\n"
            "Example: `/training 11/02/2026 jurong 7:30pm`",
            parse_mode="Markdown",
        )
        return
    date_str, venue = context.args[0], context.args[1]
    time_str        = " ".join(context.args[2:])
    chat_id         = update.effective_chat.id
    tid             = db.create_training(date_str, venue, time_str, reminder_chat_id=chat_id)

    await update.message.reply_text(
        f"📅 *Training created (#{tid})*\n"
        f"• Date: {date_str}\n"
        f"• Venue: {venue.upper()}\n"
        f"• Time: {time_str}\n\n"
        f"*Next step:* reply to the attendance message with `/attendance`, "
        f"or run `/attendance` to pick a session from the sheet.\n\n"
        f"Auto-send (see /settings): "
        + re.sub(r"[_*`\[]", "", _next_auto_text()),
        parse_mode="Markdown",
    )


def _build_attendance_msgs(sheet_data: dict, training) -> tuple[str, Optional[str]]:
    """
    Build the plain-text attendance message.

    Returns (attendance_msg, None) — kept as a tuple for call-site stability.
    Also saves attendance to DB as a side-effect.
    """
    training_date = sheet_data["date"]
    venue    = (training.get("venue") if training else None) or sheet_data.get("venue") or "TBC"
    time_str = (training.get("report_time") if training else None) or sheet_data.get("time") or "TBC"

    coming       = []
    db_attendees = []
    for name, parsed in sheet_data["attendance"].items():
        display = resolve_name(name).title()
        canon   = resolve_name(name)
        s = parsed.get("status")
        if s == "present":
            coming.append(display)
            db_attendees.append((canon, "present", None))
        elif s == "late":
            parts = ["late"]
            if parsed.get("reason"):
                parts.append(parsed["reason"])
            coming.append(f"{display} ({', '.join(parts)})")
            db_attendees.append((canon, "late", parsed.get("eta")))

    if training and db_attendees:
        db.set_attendance(training["id"], db_attendees)

    date_str = training_date.strftime("%d/%m/%y")
    att_msg  = "\n".join(
        [f"Attendance {date_str}", ""] + coming + ["", f"Location: {venue}", f"Time: {time_str}"]
    )

    return att_msg, None


async def cmd_attendance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    training = db.get_active_training()

    # Priority: reply-to message > inline args > generate from sheet
    if update.message.reply_to_message:
        text = update.message.reply_to_message.text or ""
    elif context.args:
        text = " ".join(context.args)
    else:
        # No-arg path: show the next 7 upcoming training sessions as buttons (sheet-based)
        if not _sheets_enabled:
            await update.message.reply_text(
                "Reply to the attendance message with `/attendance`\n\n"
                "Or type names directly:\n"
                "`/attendance Ally, Eunice, Ruhan (late 9pm)`",
                parse_mode="Markdown",
            )
            return

        try:
            sessions = _sheets.get_upcoming_sessions(
                SHEET_ID, SHEET_NAME, SHEET_CREDS, limit=ATTENDANCE_PICKER_SESSION_LIMIT
            )
        except Exception as e:
            logger.error("Sheet session fetch error: %s", e)
            await update.message.reply_text(f"❌ Couldn't read sheet: {e}")
            return

        if not sessions:
            await update.message.reply_text("❌ No upcoming training sessions found in the sheet.")
            return

        keyboard = []
        for s in sessions:
            label         = s["date"].strftime("%-d %b") + f"  ·  {s['venue']}  ·  {s['time']}"
            callback_data = f"att_pick_{s['date'].strftime('%d%m%Y')}"
            keyboard.append([InlineKeyboardButton(label, callback_data=callback_data)])

        await update.message.reply_text(
            "Which training do you want the attendance list for?",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
        return

    if not training:
        await update.message.reply_text(
            "❌ No active training found.\n"
            "Use `/attendance` without arguments to pick a session from the sheet.",
            parse_mode="Markdown",
        )
        return

    attendees = parse_attendance_text(text)
    if not attendees:
        await update.message.reply_text(
            "❌ Couldn't parse any names from that message.\n"
            "Make sure each name is on its own line, or separated by commas."
        )
        return

    db.set_attendance(training["id"], attendees)

    present = [n.title() for n, s, _ in attendees if s == "present"]
    late    = [(n.title(), t) for n, s, t in attendees if s == "late"]

    lines = [f"✅ *Attendance set for {training['date']}*\n"]
    if present:
        lines.append(f"*Coming ({len(present)}):*")
        lines.append(", ".join(present))
    if late:
        lines.append(f"\n*Late:*")
        for n, t in late:
            lines.append(f"• {n} (arriving {t})")

    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def callback_attendance_pick(update: Update, _context: ContextTypes.DEFAULT_TYPE):
    """Handle training date selection from /attendance inline keyboard."""
    query = update.callback_query
    await query.answer()

    date_str = query.data.replace("att_pick_", "")  # DDMMYYYY
    try:
        target_date = datetime.strptime(date_str, "%d%m%Y").date()
    except ValueError:
        await query.edit_message_text("❌ Invalid date.")
        return

    await query.edit_message_text(f"⏳ Fetching sheet for {target_date.strftime('%-d %b %Y')}…")

    try:
        sheet_data = _sheets.get_attendance(SHEET_ID, SHEET_NAME, SHEET_CREDS, target_date)
    except Exception as e:
        logger.error("Sheet fetch error in att_pick: %s", e)
        await query.edit_message_text(f"❌ Couldn't read sheet: {e}")
        return

    if sheet_data is None:
        await query.edit_message_text(
            f"❌ No column for {target_date.strftime('%-d %b %Y')} found in the sheet."
        )
        return

    # Find or auto-create a training record for this date
    try:
        date_for_db = target_date.strftime("%d/%m/%Y")
        matched_training = db.get_training_by_date(date_for_db)
        if matched_training:
            matched_training = dict(matched_training)
        if not matched_training:
            venue    = sheet_data.get("venue") or "TBC"
            time_str = sheet_data.get("time") or "TBC"
            chat_id  = query.message.chat_id
            db.create_training(date_for_db, venue, time_str, reminder_chat_id=chat_id)
            row = db.get_training_by_date(date_for_db)
            matched_training = dict(row) if row else None

        att_msg, _ = _build_attendance_msgs(sheet_data, matched_training)

        if not any(
            p.get("status") in ("present", "late")
            for p in sheet_data["attendance"].values()
        ):
            await query.edit_message_text("❌ Nobody is marked as coming in the sheet yet.")
            return

        await query.edit_message_text(att_msg)
    except Exception as e:
        logger.error("Error in callback_attendance_pick: %s", e, exc_info=True)
        await query.edit_message_text(f"❌ Something went wrong: {e}")


# Roster group headers folded into the single "CBs" section of the
# position-grouped message. Order within CBs follows roster column order
# (left-backs, then centers, then right-backs).
_CB_GROUP = "CBs"
_CB_SOURCE_LABELS = {"left-back", "left back", "centers", "center", "right-back", "right back", "backs", "cbs"}


def _display_group(label: str) -> str:
    """Map a roster column header to the label shown in the message."""
    return _CB_GROUP if label.lower().strip() in _CB_SOURCE_LABELS else label


def _build_attendancepos_msg(sheet_data: dict, positions: dict) -> str:
    """
    Build a position-grouped attendance message from sheet data and the
    positions roster. Groups and their order come straight from the roster
    (its column headers), so sheet edits need no code changes — except the
    back columns (left-back/centers/right-back), which are merged into one
    "CBs" section, members listed in roster column order (L, then C, then R).
    """
    training_date = sheet_data["date"]
    venue    = sheet_data.get("venue") or "TBC"
    time_str = sheet_data.get("time")  or "TBC"
    date_str = training_date.strftime("%d/%m/%y")

    attendance = sheet_data["attendance"]

    # Case/whitespace-insensitive name → group lookup (roster headers folded
    # into their display groups), plus each name's roster position for
    # ordering within a group.
    pos_by_name  = {k.lower().strip(): _display_group(v) for k, v in positions.items()}
    roster_index = {k.lower().strip(): i for i, k in enumerate(positions.keys())}
    group_order  = list(dict.fromkeys(_display_group(v) for v in positions.values()))

    groups: dict[str, list[tuple[int, str]]] = {label: [] for label in group_order}
    unknown: list[str] = []
    for name, parsed in attendance.items():
        if parsed.get("status") not in ("present", "late"):
            continue
        if parsed.get("status") == "late":
            parts = ["late"]
            if parsed.get("reason"):
                parts.append(parsed["reason"])
            display = f"{resolve_name(name)} ({', '.join(parts)})"
        else:
            display = resolve_name(name)
        key = name.lower().strip()
        pos = pos_by_name.get(key, "") or pos_by_name.get(resolve_name(name).lower().strip(), "")
        if pos in groups:
            order = roster_index.get(key, roster_index.get(resolve_name(name).lower().strip(), len(roster_index)))
            groups[pos].append((order, display))
        else:
            unknown.append(display)

    lines = [f"Attendance {date_str}", ""]
    for label in group_order:
        members = [display for _, display in sorted(groups[label])]
        if not members:
            continue
        lines.append(f"{label} ({len(members)})")
        for m in members:
            lines.append(m)
        lines.append("")

    if unknown:
        lines.append(f"Others ({len(unknown)})")
        for m in unknown:
            lines.append(m)
        lines.append("")

    lines += [f"Location: {venue}", f"Time: {time_str}"]
    return "\n".join(lines)


async def cmd_attendancepos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show attendance grouped by position, fetched from Google Sheets."""
    if not _sheets_enabled:
        await update.message.reply_text("❌ Google Sheets integration is not enabled.")
        return

    try:
        sessions = _sheets.get_upcoming_sessions(
            SHEET_ID, SHEET_NAME, SHEET_CREDS, limit=ATTENDANCE_PICKER_SESSION_LIMIT, today=_today_sgt(),
        )
    except Exception as e:
        logger.error("Sheet session fetch error: %s", e)
        await update.message.reply_text(f"❌ Couldn't read sheet: {e}")
        return

    if not sessions:
        await update.message.reply_text("❌ No upcoming training sessions found in the sheet.")
        return

    keyboard = []
    for s in sessions:
        label         = s["date"].strftime("%-d %b") + f"  ·  {s['venue']}  ·  {s['time']}"
        callback_data = f"attpos_pick_{s['date'].strftime('%d%m%Y')}"
        keyboard.append([InlineKeyboardButton(label, callback_data=callback_data)])

    await update.message.reply_text(
        "Which training do you want the position attendance for?",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def callback_attpos_pick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle training date selection from /attendancepos inline keyboard."""
    query = update.callback_query
    await query.answer()

    date_str = query.data.replace("attpos_pick_", "")  # DDMMYYYY
    try:
        target_date = datetime.strptime(date_str, "%d%m%Y").date()
    except ValueError:
        await query.edit_message_text("❌ Invalid date.")
        return

    await query.edit_message_text(f"⏳ Fetching sheet for {target_date.strftime('%-d %b %Y')}…")

    try:
        sheet_data = _sheets.get_attendance(SHEET_ID, SHEET_NAME, SHEET_CREDS, target_date)
    except Exception as e:
        logger.error("Sheet fetch error in attpos_pick: %s", e)
        await query.edit_message_text(f"❌ Couldn't read sheet: {e}")
        return

    if sheet_data is None:
        await query.edit_message_text(
            f"❌ No column for {target_date.strftime('%-d %b %Y')} found in the sheet."
        )
        return

    try:
        if not any(
            p.get("status") in ("present", "late")
            for p in sheet_data["attendance"].values()
        ):
            await query.edit_message_text("❌ Nobody is marked as coming in the sheet yet.")
            return

        try:
            positions = _sheets.get_positions(SHEET_ID, SHEET_POSITIONS_NAME, SHEET_CREDS)
        except Exception as e:
            logger.error("Position sheet fetch error in attpos_pick: %s", e)
            positions = {}

        msg = _build_attendancepos_msg(sheet_data, positions)
        await query.edit_message_text(msg)
    except Exception as e:
        logger.error("Error in callback_attpos_pick: %s", e, exc_info=True)
        await query.edit_message_text(f"❌ Something went wrong: {e}")


# ──────────────────────────────────────────────────────────────
# IC — NAME ALIASES
# ──────────────────────────────────────────────────────────────

@ic_only
async def cmd_alias(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /alias [sheet_name] as [display_name]  — map a sheet name to a display name
    /alias                                 — list all active aliases
    """
    if not context.args:
        aliases = db.get_all_name_aliases()
        if not aliases:
            await update.message.reply_text("ℹ️ No aliases set yet.\n\nUsage: `/alias szehan as saan`", parse_mode="Markdown")
            return
        lines = ["📋 *Name aliases (sheet → display):*\n"]
        for sheet, display in sorted(aliases.items()):
            lines.append(f"• `{sheet}` → `{display}`")
        await update.message.reply_text("\n".join(lines), parse_mode="Markdown")
        return

    raw = " ".join(context.args)
    m = re.match(r'^(\S+)\s+as\s+(\S+)$', raw, re.IGNORECASE)
    if not m:
        await update.message.reply_text(
            "Usage: `/alias [sheet_name] as [display_name]`\nExample: `/alias szehan as saan`",
            parse_mode="Markdown",
        )
        return

    sheet_name   = m.group(1).lower().strip()
    display_name = m.group(2).lower().strip()
    db.set_name_alias(sheet_name, display_name)
    NAME_ALIASES[sheet_name] = display_name
    await update.message.reply_text(
        f"✅ Alias saved: `{sheet_name}` → `{display_name}`\n\n"
        f"Sheet entries named *{sheet_name}* will now appear as *{display_name.title()}* in messages. "
        f"Both names are accepted in commands.",
        parse_mode="Markdown",
    )


@ic_only
async def cmd_unalias(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    /unalias [sheet_name]  — remove an alias
    """
    if not context.args:
        await update.message.reply_text("Usage: `/unalias [sheet_name]`", parse_mode="Markdown")
        return
    sheet_name = context.args[0].lower().strip()
    if db.remove_name_alias(sheet_name):
        NAME_ALIASES.pop(sheet_name, None)
        await update.message.reply_text(f"✅ Alias for `{sheet_name}` removed.", parse_mode="Markdown")
    else:
        await update.message.reply_text(f"❌ No alias found for `{sheet_name}`.", parse_mode="Markdown")




# ──────────────────────────────────────────────────────────────
# IC — TEAM CHAT / HANDOVER
# ──────────────────────────────────────────────────────────────

async def cmd_reminderchat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Set the team chat that attendance posts go to.

    /reminderchat                       — use the chat it's run in (group, or posted in a channel)
    /reminderchat @channelname          — from a PM: target a public channel
    /reminderchat -1001234567890        — from a PM: target any chat by numeric id

    Easier: /settings → 📍 Send to → pick a group/channel (Telegram's own picker).
    Channel posts have no sender, but only channel admins can post there, so
    that is authorisation enough; everywhere else requires IC/master.
    """
    msg  = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if chat.type != chat.CHANNEL and (not user or not db.is_ic_or_master(user.id)):
        await msg.reply_text("🔒 IC or master access required.")
        return

    chat_id, title = chat.id, chat.title
    if context.args:
        ref = context.args[0]
        try:
            target = await context.bot.get_chat(ref if ref.startswith("@") else int(ref))
            chat_id, title = target.id, target.title
        except ValueError:
            await msg.reply_text(
                "❌ Chat reference must be `@channelname` or a numeric id like `-1001234567890`.",
                parse_mode="Markdown",
            )
            return
        except Exception as e:
            logger.error("reminderchat: could not resolve %r: %s", ref, e)
            await msg.reply_text(
                f"❌ Couldn't find that chat: {e}\n"
                "Make sure the bot has been added to it as an admin."
            )
            return

    if chat_id != chat.id:
        # Prove the bot can post in the target chat before claiming success.
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text="🔔 This chat will now receive the training attendance posts.",
            )
        except Exception as e:
            logger.error("reminderchat: cannot post to %s: %s", chat_id, e)
            await msg.reply_text(
                f"⚠️ I couldn't post there: {e}\n"
                "Add the bot to the channel as an admin with permission to post, then try again."
            )
            return

    _save_team_chat(chat_id, title, user)
    await msg.reply_text(
        f"🔔 *Attendance posts will go to {'this chat' if chat_id == chat.id else (title or 'that chat')}.*\n"
        "Change when/what in /settings (in your DM with me).",
        parse_mode="Markdown",
    )


def _save_team_chat(chat_id: int, title: Optional[str], user) -> None:
    """Store the team chat everywhere it's read, and switch destination to it."""
    db.set_setting("reminder_chat", str(chat_id))
    db.set_setting(SET_CHAT_TITLE, title or "")
    db.set_setting(SET_DEST, "group")
    training_row = db.get_active_training()
    if training_row:
        db.set_training_reminder_chat(training_row["id"], chat_id)
    _log(user, "team chat set", f"{title or chat_id} ({chat_id})")


@ic_only
async def cmd_listic(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = db.list_auth()
    if not rows:
        await update.message.reply_text("No auth entries found.")
        return
    lines = ["👥 *Access List*\n"]
    for r in rows:
        icon = "👑" if r["role"] == "master" else "🔑"
        tag  = f"@{r['username']}" if r["username"] else f"ID: {r['user_id']}"
        lines.append(f"{icon} {tag} — {'main IC' if r['role'] == 'master' else 'IC'}")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{4,32}$")


async def _handover_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE, adding: bool):
    """Shared by /handover (IC) and /addic (master): confirm before creating the pending handover."""
    if not context.args:
        cmd = "addic" if adding else "handover"
        await update.message.reply_text(
            f"Usage: `/{cmd} @username`\n"
            "They'll get a link to tap — no codes to type.",
            parse_mode="Markdown",
        )
        return
    username = context.args[0].lstrip("@")
    if not _USERNAME_RE.match(username):
        await update.message.reply_text("❌ That doesn't look like a Telegram username.")
        return

    role = db.get_role(update.effective_user.id)
    if role == "master":
        effect = f"@{escape(username)} becomes an IC. You keep main IC access, other ICs stay."
    else:
        effect = (f"@{escape(username)} becomes IC and <b>current ICs lose access</b> "
                  "once they accept (the main IC keeps theirs).")
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Yes, continue", callback_data=f"ho_yes_{username}"),
        InlineKeyboardButton("❌ Cancel",        callback_data="ho_no"),
    ]])
    await update.message.reply_text(
        f"🔑 <b>Hand IC to @{escape(username)}?</b>\n\n{effect}",
        parse_mode="HTML", reply_markup=keyboard,
    )


@ic_only
async def cmd_handover(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start a handover: confirm, then share a t.me link the new IC taps to accept."""
    await _handover_prompt(update, context, adding=False)


@master_only
async def cmd_addic(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Master: add another IC without removing the existing ones."""
    await _handover_prompt(update, context, adding=True)


async def _send_accept_card(update: Update):
    """Show the incoming IC an Accept/Decline card for their pending handover."""
    user = update.effective_user
    if not user.username:
        await update.effective_message.reply_text(
            "❌ You need a Telegram username to become an IC.\n"
            "Set one in Telegram Settings → Edit Profile, then tap the link again."
        )
        return
    pending = db.get_pending_handover(user.username)
    if not pending:
        await update.effective_message.reply_text(
            "❌ No pending handover for your username.\n"
            "Ask the current IC to run /handover @yourusername and send you the link."
        )
        return
    from_name = _username_for(pending["from_user_id"])
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Accept IC role", callback_data="ho_accept"),
        InlineKeyboardButton("❌ Decline",        callback_data="ho_decline"),
    ]])
    await update.effective_message.reply_text(
        f"🔑 <b>{escape(from_name)} wants to make you an IC</b> for smuHBLogs.\n\n"
        "ICs send the weekly attendance and manage trainings. Accept?",
        parse_mode="HTML", reply_markup=keyboard,
    )


async def cmd_acceptic(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Called by the incoming IC — shows the Accept/Decline card."""
    await _send_accept_card(update)


async def callback_handover(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ho_yes_<username> / ho_no (outgoing IC) and ho_accept / ho_decline (incoming IC)."""
    query = update.callback_query
    user  = query.from_user
    data  = query.data or ""

    if data in ("ho_accept", "ho_decline"):
        await query.answer()
        pending = db.get_pending_handover(user.username) if user.username else None
        if not pending:
            await _safe_edit(query, "❌ This handover is no longer pending.")
            return
        from_id = pending["from_user_id"]
        if data == "ho_decline":
            db.delete_pending_handover(user.username)
            _log(user, "IC handover declined")
            await _safe_edit(query, "❌ Declined. Nothing changed.")
            await _try_dm(context.bot, from_id, f"ℹ️ @{user.username} declined the IC handover.")
            return

        removed = []
        if pending["from_role"] == "ic":
            removed = [r["user_id"] for r in db.list_auth() if r["role"] == "ic"]
            db.clear_ics()
        db.set_ic(user.id, user.username)
        db.delete_pending_handover(user.username)
        _log(user, "became IC", f"handed over by {_username_for(from_id)}")
        for uid in removed:
            if uid != user.id:
                await _set_commands_for(context.bot, uid, None)
        await _set_commands_for(context.bot, user.id, "ic")
        await _safe_edit(
            query,
            "✅ <b>You're now an IC!</b>\n\nTap /start to see what you can do, or /guide for the 1-minute tour.",
        )
        await _try_dm(context.bot, from_id, f"✅ @{user.username} accepted — they're now an IC.")
        return

    if not db.is_ic_or_master(user.id):
        await query.answer("🔒 IC or master access required.", show_alert=True)
        return
    await query.answer()

    if data == "ho_no":
        await _safe_edit(query, "❌ Cancelled.")
        return

    username = data.removeprefix("ho_yes_")
    if not _USERNAME_RE.match(username):
        await _safe_edit(query, "❌ Invalid username.")
        return
    role = db.get_role(user.id)
    db.set_pending_handover(username, user.id, role)
    _log(user, "IC handover started", f"to @{username}")
    link = f"https://t.me/{context.bot.username}?start=acceptic"
    await _safe_edit(
        query,
        f"⏳ <b>Ready for @{escape(username)}</b>\n\n"
        f"Send them this link:\n{link}\n\n"
        "They tap it → <b>Start</b> → <b>✅ Accept</b>. I'll tell you when they do.\n"
        "<i>Until then nothing changes.</i>",
    )


@master_only
async def cmd_removeic(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text(
            "Usage: `/removeic @username` (or use /admin → 👥 ICs)", parse_mode="Markdown",
        )
        return
    username = context.args[0].lstrip("@")
    uid = next((r["user_id"] for r in db.list_auth()
                if r["role"] == "ic" and (r["username"] or "").lower() == username.lower()), None)
    if db.remove_ic_by_username(username):
        _log(update.effective_user, "IC removed", f"@{username}")
        if uid:
            await _set_commands_for(context.bot, uid, None)
        await update.message.reply_text(
            f"✅ Removed IC access for *@{username}*.",
            parse_mode="Markdown",
        )
    else:
        await update.message.reply_text(
            f"❌ *@{username}* not found in IC list.",
            parse_mode="Markdown",
        )


# ──────────────────────────────────────────────────────────────
# FORWARDED ATTENDANCE HANDLER
# ──────────────────────────────────────────────────────────────

async def handle_text_attendance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    IC/master can forward an attendance message like:
        Attendance 18/03/26
        name1
        name2
        Location: MPSH
        Time: 745PM
    A training session is auto-created with attendance set.
    """
    if not db.is_ic_or_master(update.effective_user.id):
        return
    text = (update.message.text or "").strip()
    parsed = parse_attendance_forward(text)
    if not parsed:
        return
    date_str, venue, time_str, attendees = parsed
    tid = db.create_training(date_str, venue, time_str)
    lines = [
        f"📅 *Training created (#{tid})*",
        f"• Date: {date_str}",
        f"• Venue: {venue.upper()}",
        f"• Time: {time_str}",
        "",
    ]
    if attendees:
        db.set_attendance(tid, attendees)
        present = [n.title() for n, s, _ in attendees if s == "present"]
        late    = [(n.title(), t) for n, s, t in attendees if s == "late"]
        lines.append(f"✅ *Attendance set ({len(present) + len(late)} people)*")
        if present:
            lines.append(", ".join(present))
        if late:
            lines.append("\n*Late:*")
            for n, t in late:
                lines.append(f"• {n} (arriving {t})")
    else:
        lines.append("⚠️ No attendees found in message.")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


# ──────────────────────────────────────────────────────────────
# GOOGLE SHEETS — ATTENDANCE
# ──────────────────────────────────────────────────────────────

@ic_only
async def cmd_sheetattendance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Pull today's attendance directly from the Google Sheet."""
    if not _sheets_enabled:
        await update.message.reply_text(
            "❌ Google Sheets not configured.\n"
            "Set `SHEET_ID`, `SHEET_NAME`, and `SHEET_CREDS` in your `.env` file.",
            parse_mode="Markdown",
        )
        return

    target = date.today()
    # Allow optional date arg: /sheetattendance DD/MM/YYYY
    if context.args:
        try:
            target = datetime.strptime(context.args[0], "%d/%m/%Y").date()
        except ValueError:
            await update.message.reply_text("❌ Date format: `DD/MM/YYYY`", parse_mode="Markdown")
            return

    await update.message.reply_text("⏳ Fetching sheet…")
    try:
        result = _sheets.get_attendance(SHEET_ID, SHEET_NAME, SHEET_CREDS, target)
    except Exception as e:
        logger.error("Sheet fetch error: %s", e)
        await update.message.reply_text(f"❌ Couldn't read sheet: {e}")
        return

    if result is None:
        await update.message.reply_text(
            f"❌ No column found for {target.strftime('%-d %b %Y')} in the sheet.\n"
            "Check that the date exists in row 3."
        )
        return

    attendance = result["attendance"]
    if not attendance:
        await update.message.reply_text("❌ No names found in the sheet.")
        return

    # Group by status
    present, late, absent, tbc, no_resp, other = [], [], [], [], [], []
    for name, parsed in attendance.items():
        s = parsed.get("status")
        rname = resolve_name(name)
        if s == "present":
            present.append(rname)
        elif s == "late":
            late.append((rname, parsed))
        elif s == "absent":
            absent.append((rname, parsed))
        elif s == "tbc":
            tbc.append((rname, parsed))
        elif s == "no response":
            no_resp.append(rname)
        else:
            other.append((rname, parsed))

    venue_str = f" · {result['venue']}" if result["venue"] else ""
    time_str  = f" · {result['time']}"  if result["time"]  else ""
    lines = [
        f"📊 *Sheet attendance — {target.strftime('%-d %b %Y')}{venue_str}{time_str}*\n"
    ]

    if present:
        lines.append(f"✅ *Coming ({len(present)}):* {', '.join(present)}")
    if late:
        lines.append(f"\n⏰ *Late ({len(late)}):*")
        for name, p in late:
            detail_parts = []
            if p.get("reason"):
                detail_parts.append(p["reason"])
            if p.get("eta"):
                detail_parts.append(f"ETA {p['eta']}")
            detail = f" ({', '.join(detail_parts)})" if detail_parts else ""
            lines.append(f"  • {name}{detail}")
    if absent:
        lines.append(f"\n❌ *Absent ({len(absent)}):*")
        for name, p in absent:
            reason = f" — {p['reason']}" if p.get("reason") else ""
            lines.append(f"  • {name}{reason}")
    if tbc:
        lines.append(f"\n❓ *TBC ({len(tbc)}):*")
        for name, p in tbc:
            reason = f" ({p['reason']})" if p.get("reason") else ""
            lines.append(f"  • {name}{reason}")
    if no_resp:
        lines.append(f"\n— *No response ({len(no_resp)}):* {', '.join(no_resp)}")

    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")



# ──────────────────────────────────────────────────────────────
# SHARED HELPERS — settings, destination, activity log
# ──────────────────────────────────────────────────────────────

def escape(text) -> str:
    """HTML-escape for Telegram (quotes left alone — they don't need it)."""
    return _html.escape(str(text), quote=False)


def _cfg(key: str) -> str:
    """A runtime setting, falling back to its default."""
    val = db.get_setting(key)
    return val if val else _DEFAULTS.get(key, "")


def _cfg_time(key: str) -> tuple[int, int]:
    try:
        hour, minute = (int(p) for p in _cfg(key).split(":"))
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute
    except ValueError:
        pass
    hour, minute = (int(p) for p in _DEFAULTS[key].split(":"))
    return hour, minute


def _hhmm(key: str) -> str:
    hour, minute = _cfg_time(key)
    return f"{hour:02d}:{minute:02d}"


def _who(user) -> str:
    if user is None:
        return "🤖 bot"
    return f"@{user.username}" if getattr(user, "username", None) else (user.first_name or str(user.id))


def _log(user, action: str, detail: str = "") -> None:
    """Write to the activity log the main IC sees in /admin. Never raises."""
    logger.info("[activity] %s — %s %s", _who(user), action, detail)
    try:
        db.log_event(
            datetime.now(SGT).strftime("%Y-%m-%d %H:%M"),
            user.id if user else None, _who(user), action, detail,
        )
    except Exception as e:
        logger.error("Activity log write failed: %s", e)


def _int_or_none(val) -> Optional[int]:
    try:
        return int(val) if val else None
    except ValueError:
        return None


def _username_for(user_id) -> str:
    for r in db.list_auth():
        if r["user_id"] == user_id and r["username"]:
            return f"@{r['username']}"
    return "the main IC" if user_id == MASTER_ID else f"user {user_id}"


def _default_reminder_chat() -> Optional[int]:
    """The team chat id (set via /settings or /reminderchat), if any."""
    val = db.get_setting("reminder_chat")
    try:
        return int(val) if val else None
    except ValueError:
        logger.error("Invalid reminder_chat setting: %r", val)
        return None


def _team_chat_label() -> str:
    chat = _default_reminder_chat()
    if not chat:
        return "⚠️ no team chat set"
    title = db.get_setting(SET_CHAT_TITLE)
    return f"👥 {title}" if title else f"👥 chat {chat}"


def _dest_for(presser_id: Optional[int]) -> tuple[Optional[int], str]:
    """
    (chat_id, label) attendance messages go to. In DM mode that's the DM of
    whoever tapped Send (presser_id), or — for automatic sends — the IC who
    picked DM mode in /settings.
    """
    if _cfg(SET_DEST) == "dm":
        if presser_id:
            return presser_id, "💬 your DM with me"
        uid = _int_or_none(db.get_setting(SET_DEST_DM)) or MASTER_ID
        return uid, f"💬 {_username_for(uid)}'s DM with me"
    return _default_reminder_chat(), _team_chat_label()


def _dest_label_generic() -> str:
    if _cfg(SET_DEST) == "dm":
        return "💬 DM with me (whoever taps Send) — forward it yourself"
    return _team_chat_label()


def _fmt_label(fmt: Optional[str] = None) -> str:
    return "🧩 By position" if (fmt or _cfg(SET_FORMAT)) == "pos" else "📋 Normal list"


def _ic_targets() -> list[int]:
    """Who gets the scheduled DMs: every IC, or the master if there are none."""
    rows = db.list_auth()
    targets = [r["user_id"] for r in rows if r["role"] == "ic"]
    return targets or [r["user_id"] for r in rows if r["role"] == "master"]


async def _try_dm(bot_obj, user_id: int, text: str, **kwargs) -> bool:
    try:
        await bot_obj.send_message(chat_id=user_id, text=text, **kwargs)
        return True
    except Exception as e:
        # Telegram only lets bots DM users who have messaged them first.
        logger.warning("DM to %s failed: %s", user_id, e)
        return False


async def _safe_edit(query, text: str, markup=None, html: bool = True) -> None:
    """edit_message_text that ignores 'message is not modified'."""
    try:
        await query.edit_message_text(
            text, parse_mode="HTML" if html else None,
            reply_markup=markup, disable_web_page_preview=True,
        )
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


def _fmt_day(d: date) -> str:
    return d.strftime("%a %-d %b")


def _coming_count(sheet_data: dict) -> int:
    return sum(1 for p in sheet_data["attendance"].values() if p.get("status") in ("present", "late"))


def _ensure_training(sheet_data: dict) -> dict:
    """The scheduled training record for this sheet session, created if missing."""
    date_str = sheet_data["date"].strftime("%d/%m/%Y")
    row = db.get_training_by_date(date_str)
    if not row:
        db.create_training(date_str, sheet_data.get("venue") or "TBC", sheet_data.get("time") or "TBC")
        row = db.get_training_by_date(date_str)
    return dict(row)


def _load_positions() -> dict:
    try:
        return _sheets.get_positions(SHEET_ID, SHEET_POSITIONS_NAME, SHEET_CREDS)
    except Exception as e:
        logger.warning("Positions fetch failed: %s", e)
        return {}


def _build_msg(sheet_data: dict, training: Optional[dict], fmt: str, positions: dict) -> str:
    """The attendance message in the chosen format (also saves attendance to the DB)."""
    att_msg, _ = _build_attendance_msgs(sheet_data, training)
    return _build_attendancepos_msg(sheet_data, positions) if fmt == "pos" else att_msg


def _today_sgt() -> date:
    return datetime.now(SGT).date()


def _next_weekly_run(now: datetime) -> datetime:
    day = int(_cfg(SET_WEEK_DAY))
    hour, minute = _cfg_time(SET_WEEK_TIME)
    run = datetime.combine(now.date(), datetime.min.time(), tzinfo=SGT).replace(hour=hour, minute=minute)
    run += timedelta(days=(day - now.weekday()) % 7)
    done_key = _week_key(run.date() + timedelta(days=1))
    if run <= now and (run.date() != now.date() or db.get_setting(WEEKLY_DONE_KEY) == done_key):
        run += timedelta(days=7)
    return run


def _next_auto_text() -> str:
    mode = _cfg(SET_SCHEDULE)
    ask  = _cfg(SET_SEND_MODE) == "ask"
    if mode == "off":
        return "Nothing — automatic sending is off (use /week or /blast)."
    if mode == "daily":
        how = (f"ICs get a heads-up at {_hhmm(SET_HEADS_TIME)}, then it's posted at "
               f"{_hhmm(SET_POST_TIME)}" if ask else f"posted automatically at {_hhmm(SET_POST_TIME)}")
        return f"The day before each training: {how} → {_dest_label_generic()}."
    run = _next_weekly_run(datetime.now(SGT))
    how = "ICs get a card to confirm" if ask else "next week's attendance is sent automatically"
    return f"{run.strftime('%a %-d %b, %H:%M')}: {how} → {_dest_label_generic()}."


# Retry throttle for scheduled jobs after a sheet error (in-memory).
_RETRY_AT: dict[str, datetime] = {}


def _throttled(name: str, now: datetime) -> bool:
    t = _RETRY_AT.get(name)
    return bool(t and now < t)


def _retry_later(name: str, now: datetime, minutes: int = 10) -> None:
    _RETRY_AT[name] = now + timedelta(minutes=minutes)


# ──────────────────────────────────────────────────────────────
# SCHEDULER — one tick a minute decides what (if anything) is due
# ──────────────────────────────────────────────────────────────

async def _scheduler_tick(context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Runs every minute. Times/modes live in the settings table so they can be
    changed in-bot without a redeploy. Each job is gated by its time and a
    "done for this date/week" marker, so restarts catch up but never repeat.
    """
    if not _sheets_enabled:
        return
    now  = datetime.now(SGT)
    mode = _cfg(SET_SCHEDULE)
    try:
        if mode == "weekly":
            await _weekly_job(context.bot, now)
        elif mode == "daily":
            if _cfg(SET_SEND_MODE) == "ask":
                await _ic_reminder_job(context.bot, now)
            await _auto_attendance_job(context.bot, now)
    except Exception as e:
        logger.error("Scheduler tick failed: %s", e, exc_info=True)


async def _auto_attendance_job(bot_obj, now: datetime) -> None:
    """Daily mode: at the post time, send tomorrow's attendance once."""
    hour, minute = _cfg_time(SET_POST_TIME)
    if (now.hour, now.minute) < (hour, minute):
        return

    tomorrow = now.date() + timedelta(days=1)
    date_str = tomorrow.strftime("%d/%m/%Y")
    if db.get_setting(DAILY_DONE_KEY) == date_str or _throttled("daily", now):
        return

    def _done():
        db.set_setting(DAILY_DONE_KEY, date_str)

    if db.has_cleared_training(date_str):
        _done()
        return  # cancelled via /cancel — stay silent
    if db.get_setting(AUTO_POST_SKIP_KEY) == date_str:
        _done()
        _log(None, "day-before post skipped", f"{date_str}: an IC tapped No")
        return
    row = db.get_training_by_date(date_str)
    if row and dict(row).get("attendance_pos_sent_at"):
        _done()
        return  # already sent (weekly card, /blast or an earlier run)

    try:
        sheet_data = _sheets.get_attendance(SHEET_ID, SHEET_NAME, SHEET_CREDS, tomorrow)
    except Exception as e:
        logger.warning("Auto-attendance sheet check failed: %s", e)
        _retry_later("daily", now)
        return
    if sheet_data is None:
        _done()
        return  # no (visible) session tomorrow

    training = _ensure_training(sheet_data)
    ok, detail = await _send_attendance_post(bot_obj, training, sheet_data)
    _done()
    if ok:
        _log(None, "day-before post sent", f"{_fmt_day(tomorrow)} → {detail}")
    else:
        _log(None, "day-before post NOT sent", f"{_fmt_day(tomorrow)}: {detail}")


async def _send_attendance_post(bot_obj, training: dict, sheet_data: Optional[dict] = None) -> tuple[bool, str]:
    """
    Post one training's attendance to the configured destination in the
    configured format and mark it sent. Returns (ok, dest label or reason).
    """
    chat_id, label = _dest_for(None)
    if not chat_id:
        return False, "no team chat set — open /settings → Send to"

    if sheet_data is None:
        try:
            training_date = datetime.strptime(training["date"], "%d/%m/%Y").date()
        except ValueError:
            return False, f"couldn't parse training date {training['date']!r}"
        try:
            sheet_data = _sheets.get_attendance(SHEET_ID, SHEET_NAME, SHEET_CREDS, training_date)
        except Exception as e:
            logger.error("Attendance post: sheet fetch failed: %s", e)
            return False, f"couldn't read sheet: {e}"
        if sheet_data is None:
            return False, f"no column for {training['date']} in the sheet"

    if not _coming_count(sheet_data):
        return False, "nobody is marked as coming yet"

    fmt = _cfg(SET_FORMAT)
    out_msg = _build_msg(sheet_data, training, fmt, _load_positions() if fmt == "pos" else {})
    try:
        await bot_obj.send_message(chat_id=chat_id, text=out_msg)
    except Exception as e:
        logger.error("Attendance post to chat %s failed: %s", chat_id, e)
        return False, f"couldn't post to {label}: {e}"
    db.mark_attendance_pos_sent(training["id"])
    return True, label


async def _ic_reminder_job(bot_obj, now: datetime) -> None:
    """Daily + ask mode: the morning before, DM ICs a heads-up with Yes/No buttons."""
    hour, minute = _cfg_time(SET_HEADS_TIME)
    if (now.hour, now.minute) < (hour, minute):
        return

    tomorrow = now.date() + timedelta(days=1)
    date_str = tomorrow.strftime("%d/%m/%Y")
    if db.get_setting(IC_REMINDER_KEY) == date_str or _throttled("heads", now):
        return

    if db.has_cleared_training(date_str):
        db.set_setting(IC_REMINDER_KEY, date_str)
        return
    try:
        sheet_data = _sheets.get_attendance(SHEET_ID, SHEET_NAME, SHEET_CREDS, tomorrow)
    except Exception as e:
        logger.warning("IC reminder sheet check failed: %s", e)
        _retry_later("heads", now)
        return
    db.set_setting(IC_REMINDER_KEY, date_str)
    if sheet_data is None:
        return  # no session in the sheet tomorrow

    row = db.get_training_by_date(date_str)
    venue    = (row["venue"] if row else None) or sheet_data.get("venue") or "TBC"
    time_str = (row["report_time"] if row else None) or sheet_data.get("time") or "TBC"
    msg = (
        f"⚠️ <b>Training tomorrow!</b>\n"
        f"📅 {_fmt_day(tomorrow)} · {escape(venue)} · {escape(time_str)} "
        f"— {_coming_count(sheet_data)} coming so far\n\n"
        f"I'll post the attendance ({_fmt_label()}) to {escape(_dest_label_generic())} "
        f"at {_hhmm(SET_POST_TIME)}.\n\n"
        f"<b>Should I send it?</b> (no answer = it goes out as usual)"
    )
    date_key = tomorrow.strftime("%Y%m%d")
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Yes", callback_data=f"autopost_yes_{date_key}"),
        InlineKeyboardButton("❌ No",  callback_data=f"autopost_no_{date_key}"),
    ]])
    sent = 0
    for uid in _ic_targets():
        sent += await _try_dm(bot_obj, uid, msg, parse_mode="HTML", reply_markup=keyboard)
    _log(None, "IC heads-up sent", f"{_fmt_day(tomorrow)} to {sent} IC(s)")


async def callback_autopost(update: Update, _context: ContextTypes.DEFAULT_TYPE):
    """
    Handle the Yes/No buttons on the IC heads-up DM. "No" stores a skip marker
    for that date so _auto_attendance_job won't post; "Yes" clears it.
    """
    query = update.callback_query
    await query.answer()

    if not db.is_ic_or_master(query.from_user.id):
        await query.edit_message_text("🔒 IC or master access required.")
        return

    match = re.fullmatch(r"autopost_(yes|no)_(\d{8})", query.data or "")
    if not match:
        logger.error("callback_autopost: unexpected data %r", query.data)
        await query.edit_message_text("❌ Invalid choice — please try again.")
        return
    choice, date_key = match.groups()
    try:
        date_str = datetime.strptime(date_key, "%Y%m%d").strftime("%d/%m/%Y")
    except ValueError:
        logger.error("callback_autopost: bad date %r", date_key)
        await query.edit_message_text("❌ Invalid date — please try again.")
        return

    training_row = db.get_training_by_date(date_str)
    if training_row and dict(training_row).get("attendance_pos_sent_at"):
        await query.edit_message_text(f"ℹ️ The attendance for {date_str} has already been posted.")
        return

    post_time = _hhmm(SET_POST_TIME)
    user = query.from_user
    if choice == "no":
        db.set_setting(AUTO_POST_SKIP_KEY, date_str)
        _log(user, "tapped No on heads-up", date_str)
        await query.edit_message_text(
            f"❌ Got it — the {post_time} attendance post for {date_str} won't be sent.\n"
            f"Use /blast if you want to send it manually later."
        )
        return

    if db.get_setting(AUTO_POST_SKIP_KEY) == date_str:
        db.set_setting(AUTO_POST_SKIP_KEY, "")
    _log(user, "tapped Yes on heads-up", date_str)
    if db.get_setting(DAILY_DONE_KEY) == date_str:
        await query.edit_message_text(
            f"ℹ️ The {post_time} post time has already passed — use /blast to send it now."
        )
        return
    await query.edit_message_text(
        f"✅ Confirmed — the attendance for {date_str} will be posted at {post_time}."
    )


# ──────────────────────────────────────────────────────────────
# IC — /blast (one session, now)
# ──────────────────────────────────────────────────────────────

@ic_only
async def cmd_blast(update: Update, _context: ContextTypes.DEFAULT_TYPE):
    """
    Manually send one training's attendance now.
    Step 1: pick the session. Step 2: pick the message type. Step 3: confirm.
    """
    if not _sheets_enabled:
        await update.message.reply_text("❌ Google Sheets integration is not enabled.")
        return
    if not _dest_for(update.effective_user.id)[0]:
        await update.message.reply_text(
            "❌ No team chat set yet. Open /settings → 📍 Send to and pick one."
        )
        return

    try:
        sessions = _sheets.get_upcoming_sessions(
            SHEET_ID, SHEET_NAME, SHEET_CREDS, limit=ATTENDANCE_PICKER_SESSION_LIMIT, today=_today_sgt(),
        )
    except Exception as e:
        logger.error("Sheet session fetch error in /blast: %s", e)
        await update.message.reply_text(f"❌ Couldn't read sheet: {e}")
        return
    if not sessions:
        await update.message.reply_text("❌ No upcoming training sessions found in the sheet.")
        return

    keyboard = []
    for s in sessions:
        label         = s["date"].strftime("%-d %b") + f"  ·  {s['venue']}  ·  {s['time']}"
        callback_data = f"blast_pick_{s['date'].strftime('%d%m%Y')}"
        keyboard.append([InlineKeyboardButton(label, callback_data=callback_data)])
    keyboard.append([InlineKeyboardButton("✖️ Close", callback_data="blast_no")])

    await update.message.reply_text(
        "Which training do you want to send now?",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def callback_blast_pick(update: Update, _context: ContextTypes.DEFAULT_TYPE):
    """Step 2 of /blast: choose the message type for the picked date."""
    query = update.callback_query
    if not db.is_ic_or_master(query.from_user.id):
        await query.answer("🔒 IC or master access required.", show_alert=True)
        return
    await query.answer()

    date_str = query.data.replace("blast_pick_", "")  # DDMMYYYY
    keyboard = [[
        InlineKeyboardButton("📋 Normal",      callback_data=f"blast_type_{date_str}_norm"),
        InlineKeyboardButton("🧩 By position", callback_data=f"blast_type_{date_str}_pos"),
    ], [InlineKeyboardButton("✖️ Close", callback_data="blast_no")]]
    await query.edit_message_text(
        "What type of attendance message?",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def callback_blast_type(update: Update, _context: ContextTypes.DEFAULT_TYPE):
    """Step 3 of /blast: confirm before sending."""
    query = update.callback_query
    if not db.is_ic_or_master(query.from_user.id):
        await query.answer("🔒 IC or master access required.", show_alert=True)
        return
    await query.answer()

    m = re.match(r"^blast_type_(\d{8})_(norm|pos)$", query.data)
    if not m:
        await query.edit_message_text("❌ Invalid selection.")
        return
    try:
        target_date = datetime.strptime(m.group(1), "%d%m%Y").date()
    except ValueError:
        await query.edit_message_text("❌ Invalid date.")
        return
    _, label = _dest_for(query.from_user.id)
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Yes, send", callback_data=f"blast_go_{m.group(1)}_{m.group(2)}"),
        InlineKeyboardButton("❌ Cancel",    callback_data="blast_no"),
    ]])
    await _safe_edit(
        query,
        f"📤 Send the <b>{_fmt_label(m.group(2))}</b> attendance for "
        f"<b>{_fmt_day(target_date)}</b> to <b>{escape(label)}</b> now?",
        keyboard,
    )


async def callback_blast_go(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Final step of /blast: build the chosen message and send it."""
    query = update.callback_query
    if not db.is_ic_or_master(query.from_user.id):
        await query.answer("🔒 IC or master access required.", show_alert=True)
        return
    await query.answer()

    if query.data == "blast_no":
        await query.edit_message_text("❌ Cancelled — nothing sent.")
        return
    m = re.match(r"^blast_go_(\d{8})_(norm|pos)$", query.data)
    if not m:
        await query.edit_message_text("❌ Invalid selection.")
        return
    try:
        target_date = datetime.strptime(m.group(1), "%d%m%Y").date()
    except ValueError:
        await query.edit_message_text("❌ Invalid date.")
        return
    msg_type = m.group(2)

    chat_id, label = _dest_for(query.from_user.id)
    if not chat_id:
        await query.edit_message_text("❌ No team chat set yet. Open /settings → 📍 Send to.")
        return

    await query.edit_message_text(f"⏳ Fetching sheet for {target_date.strftime('%-d %b %Y')}…")
    try:
        sheet_data = _sheets.get_attendance(SHEET_ID, SHEET_NAME, SHEET_CREDS, target_date)
    except Exception as e:
        logger.error("Sheet fetch error in blast_go: %s", e)
        await query.edit_message_text(f"❌ Couldn't read sheet: {e}")
        return
    if sheet_data is None:
        await query.edit_message_text(
            f"❌ No column for {target_date.strftime('%-d %b %Y')} found in the sheet."
        )
        return
    if not _coming_count(sheet_data):
        await query.edit_message_text("❌ Nobody is marked as coming in the sheet yet.")
        return

    try:
        training = _ensure_training(sheet_data)
        out_msg  = _build_msg(sheet_data, training, msg_type,
                              _load_positions() if msg_type == "pos" else {})
        await context.bot.send_message(chat_id=chat_id, text=out_msg)
        db.mark_attendance_pos_sent(training["id"])
    except Exception as e:
        logger.error("Blast post to chat %s failed: %s", chat_id, e, exc_info=True)
        _log(query.from_user, "blast FAILED", f"{_fmt_day(target_date)}: {e}")
        await query.edit_message_text(
            f"❌ Couldn't post to {label}: {e}\n"
            "Make sure the bot is an admin there."
        )
        return

    _log(query.from_user, "blast sent", f"{_fmt_day(target_date)} ({_fmt_label(msg_type)}) → {label}")
    await query.edit_message_text(
        f"✅ Sent the {_fmt_label(msg_type)} attendance for {_fmt_day(target_date)} to {label}."
    )


# ──────────────────────────────────────────────────────────────
# IC — WEEKLY CARD (/week and the Sunday job)
# ──────────────────────────────────────────────────────────────
# One card per week (keyed by the week's start date). State lives in settings:
#   wk_sel_<YYYYMMDD>    JSON {DDMMYYYY: include?} — toggles; default = not yet sent
#   wk_status_<YYYYMMDD> "sent|@who|when|n" or "skipped|@who|when" once done
# Sessions already sent (any path) are marked on their training record, so
# nothing is double-posted by the day-before job or a second card.

_WEEK_CACHE: dict[str, tuple[float, list]] = {}
_WEEK_CACHE_TTL = 90  # seconds — toggling buttons re-renders from cache
_SENDING: set[str] = set()


def _week_key(start: date) -> str:
    return start.strftime("%Y%m%d")


def _dkey(d: date) -> str:
    return d.strftime("%d%m%Y")


def _fetch_week(start: date, fresh: bool = False) -> list[dict]:
    key = _week_key(start)
    hit = _WEEK_CACHE.get(key)
    if not fresh and hit and time.monotonic() - hit[0] < _WEEK_CACHE_TTL:
        return hit[1]
    data = _sheets.get_sessions_in_range(
        SHEET_ID, SHEET_NAME, SHEET_CREDS, start, start + timedelta(days=6),
    )
    _WEEK_CACHE[key] = (time.monotonic(), data)
    return data


def _week_sel(key: str) -> dict:
    try:
        return json.loads(db.get_setting(f"wk_sel_{key}") or "{}")
    except ValueError:
        return {}


def _week_status(key: str) -> Optional[str]:
    return db.get_setting(f"wk_status_{key}") or None


def _session_rows(data: list[dict], key: str) -> list[dict]:
    sel = _week_sel(key)
    rows = []
    for sd in data:
        d  = sd["date"]
        ds = d.strftime("%d/%m/%Y")
        cancelled = db.has_cleared_training(ds)
        tr   = db.get_training_by_date(ds)
        sent = bool(tr and dict(tr).get("attendance_pos_sent_at"))
        rows.append({
            "sd": sd, "date": d, "cancelled": cancelled, "sent": sent,
            "coming": _coming_count(sd),
            "include": (not cancelled) and bool(sel.get(_dkey(d), not sent)),
        })
    return rows


def _sendable(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r["include"] and r["coming"] > 0]


def _session_line(r: dict) -> str:
    sd   = r["sd"]
    bits = [_fmt_day(r["date"])] + [escape(x) for x in (sd.get("venue"), sd.get("time")) if x]
    base = " · ".join(bits)
    if r["cancelled"]:
        return f"🚫 <s>{base}</s> — cancelled"
    note = f"{r['coming']} coming" if r["coming"] else "nobody marked coming yet"
    if r["sent"]:
        note += " · 📨 already sent"
    return f"{'✅' if r['include'] else '⬜'} {base} — {note}"


def _status_text(status: str) -> str:
    parts = status.split("|")
    if parts[0] == "sent" and len(parts) >= 4:
        return f"✅ <b>Sent</b> {parts[3]} message(s) — {escape(parts[1])}, {escape(parts[2])}."
    if parts[0] == "skipped" and len(parts) >= 3:
        return f"⏭ <b>Skipped this week</b> — {escape(parts[1])}, {escape(parts[2])}."
    return escape(status)


def _week_card(start: date, data: list[dict]) -> tuple[str, Optional[InlineKeyboardMarkup]]:
    key  = _week_key(start)
    end  = start + timedelta(days=6)
    rows = _session_rows(data, key)
    status = _week_status(key)
    lines = [f"📅 <b>Attendance for {start.strftime('%a %-d %b')} – {end.strftime('%a %-d %b')}</b>", ""]
    if not rows:
        lines.append("No trainings in the sheet for these days — nothing to send. 🎉")
        return "\n".join(lines), InlineKeyboardMarkup(
            [[InlineKeyboardButton("⚙️ Settings", callback_data="cfg_open")]]
        )

    lines += [_session_line(r) for r in rows]
    lines += ["", f"<b>Format:</b> {_fmt_label()}", f"<b>Send to:</b> {escape(_dest_label_generic())}"]

    if status:
        lines += ["", _status_text(status)]
        return "\n".join(lines), InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔄 Reopen this week", callback_data=f"wk_reopen_{key}")]]
        )

    lines += ["", "<i>Tap a training to include ✅ or skip ⬜ it.</i>"]
    kb = []
    for r in rows:
        d = r["date"]
        if r["cancelled"]:
            kb.append([InlineKeyboardButton(f"🚫 {_fmt_day(d)} (cancelled)", callback_data=f"wk_cx_{key}_{_dkey(d)}")])
        else:
            kb.append([InlineKeyboardButton(
                f"{'✅' if r['include'] else '⬜'} {_fmt_day(d)}", callback_data=f"wk_tog_{key}_{_dkey(d)}",
            )])
    other = "📋 Normal" if _cfg(SET_FORMAT) == "pos" else "🧩 By position"
    kb.append([
        InlineKeyboardButton("👀 Preview", callback_data=f"wk_prev_{key}"),
        InlineKeyboardButton(f"🔁 {other}", callback_data=f"wk_fmt_{key}"),
    ])
    n = len(_sendable(rows))
    if n:
        kb.append([InlineKeyboardButton(f"📤 Send {n} message{'s' if n != 1 else ''}", callback_data=f"wk_ask_{key}")])
    kb.append([
        InlineKeyboardButton("⏭ Skip this week", callback_data=f"wk_skip_{key}"),
        InlineKeyboardButton("⚙️ Settings",      callback_data="cfg_open"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(kb)


async def _send_week(bot_obj, start: date, data: list[dict], user) -> tuple[list, str, int]:
    """
    Send one attendance message per included training. Returns
    (results [(row, ok, note)], dest label, sent count). Marks the week done
    when at least one message went out.
    """
    key  = _week_key(start)
    rows = _session_rows(data, key)
    chat_id, label = _dest_for(user.id if user else None)
    if not chat_id:
        return [], "⚠️ no team chat set", 0

    fmt = _cfg(SET_FORMAT)
    positions = _load_positions() if fmt == "pos" else {}
    results, sent = [], 0
    for r in rows:
        if r["cancelled"] or not r["include"]:
            continue
        if not r["coming"]:
            results.append((r, False, "nobody marked coming — not sent"))
            continue
        try:
            training = _ensure_training(r["sd"])
            await bot_obj.send_message(chat_id=chat_id, text=_build_msg(r["sd"], training, fmt, positions))
            db.mark_attendance_pos_sent(training["id"])
            sent += 1
            results.append((r, True, "sent"))
        except Exception as e:
            logger.error("Weekly send for %s failed: %s", r["date"], e)
            results.append((r, False, f"failed: {e}"))

    rng = f"{start.strftime('%-d %b')}–{(start + timedelta(days=6)).strftime('%-d %b')}"
    fails = [f"{_fmt_day(r['date'])} ({note})" for r, ok, note in results if not ok]
    if sent:
        when = datetime.now(SGT).strftime("%a %-d %b %H:%M")
        db.set_setting(f"wk_status_{key}", f"sent|{_who(user)}|{when}|{sent}")
    if not results:
        _log(user, "week: nothing to send", f"{rng} — no ticked trainings")
    else:
        _log(user, "week sent" if sent else "week send FAILED",
             f"{sent} msg(s) for {rng} → {label}" + (f"; not sent: {', '.join(fails)}" if fails else ""))
    return results, label, sent


def _results_text(results: list, label: str, sent: int) -> str:
    lines = [f"{'✅ <b>Done!</b>' if sent else '❌ <b>Nothing sent.</b>'} "
             f"Sent {sent} message{'s' if sent != 1 else ''} to {escape(label)}.", ""]
    for r, ok, note in results:
        icon = "✅" if ok else ("⏭" if note.startswith("nobody") else "❌")
        lines.append(f"{icon} {_fmt_day(r['date'])}" + ("" if ok else f" — {escape(note)}"))
    if not results:
        lines.append("Nothing was ticked to send.")
    return "\n".join(lines)


async def _send_preview(bot_obj, chat_id: int, data: list[dict], key: str) -> None:
    rows = _sendable(_session_rows(data, key))
    if not rows:
        await bot_obj.send_message(chat_id=chat_id, text="👀 Nothing ticked to preview.")
        return
    fmt = _cfg(SET_FORMAT)
    positions = _load_positions() if fmt == "pos" else {}
    await bot_obj.send_message(
        chat_id=chat_id, parse_mode="HTML",
        text=f"👀 <b>Preview</b> — exactly what will be posted ({len(rows)} message(s)). Nothing sent yet.",
    )
    for r in rows:
        # training=None: preview must not write attendance to the DB
        await bot_obj.send_message(chat_id=chat_id, text=_build_msg(r["sd"], None, fmt, positions))


def _week_start_for_manual() -> date:
    """/week on the weekly day means next week; any other day means from today."""
    today = _today_sgt()
    return today + timedelta(days=1) if today.weekday() == int(_cfg(SET_WEEK_DAY)) else today


@ic_only
async def cmd_week(update: Update, _context: ContextTypes.DEFAULT_TYPE):
    """Open the weekly attendance card for the coming 7 days."""
    if not _sheets_enabled:
        await update.message.reply_text("❌ Google Sheets integration is not enabled.")
        return
    start = _week_start_for_manual()
    wait = await update.message.reply_text("⏳ Checking the sheet…")
    try:
        data = _fetch_week(start, fresh=True)
    except Exception as e:
        logger.error("Sheet fetch error in /week: %s", e)
        await wait.edit_text(f"❌ Couldn't read sheet: {e}")
        return
    text, markup = _week_card(start, data)
    await wait.edit_text(text, parse_mode="HTML", reply_markup=markup)


async def callback_week(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user  = query.from_user
    if not db.is_ic_or_master(user.id):
        await query.answer("🔒 IC or master access required.", show_alert=True)
        return
    m = re.fullmatch(r"wk_(tog|cx|prev|fmt|ask|go|back|skip|skipok|reopen)_(\d{8})(?:_(\d{8}))?", query.data or "")
    if not m:
        await query.answer("❌ Invalid button.", show_alert=True)
        return
    action, key, dkey = m.groups()
    start = datetime.strptime(key, "%Y%m%d").date()

    if action == "cx":
        await query.answer("This training is cancelled. Use /cancel to restore it.", show_alert=True)
        return
    status = _week_status(key)
    if status and action not in ("back", "reopen"):
        await query.answer("This week's already done ✅", show_alert=True)
        action = "back"
    elif key in _SENDING:
        await query.answer("⏳ Already sending…", show_alert=True)
        return
    else:
        await query.answer()

    try:
        data = _fetch_week(start, fresh=(action in ("go", "reopen")))
    except Exception as e:
        logger.error("Sheet fetch error in week card: %s", e)
        await _safe_edit(query, f"❌ Couldn't read sheet: {escape(str(e))}")
        return

    if action == "tog":
        sel  = _week_sel(key)
        row  = next((r for r in _session_rows(data, key) if _dkey(r["date"]) == dkey), None)
        if row:
            sel[dkey] = not row["include"]
            db.set_setting(f"wk_sel_{key}", json.dumps(sel))

    elif action == "fmt":
        new = "norm" if _cfg(SET_FORMAT) == "pos" else "pos"
        db.set_setting(SET_FORMAT, new)
        _log(user, "format changed", _fmt_label(new))

    elif action == "reopen":
        db.set_setting(f"wk_status_{key}", "")
        _log(user, "week reopened", key)

    elif action == "prev":
        await _send_preview(context.bot, query.message.chat_id, data, key)
        text, markup = _week_card(start, data)
        await _safe_edit(query, "👀 Preview sent below ⬇️ — the card moved down too.")
        await context.bot.send_message(query.message.chat_id, text, parse_mode="HTML", reply_markup=markup)
        return

    elif action == "ask":
        rows  = _session_rows(data, key)
        ready = _sendable(rows)
        chat_id, label = _dest_for(user.id)
        back  = InlineKeyboardButton("↩️ Back", callback_data=f"wk_back_{key}")
        if not chat_id:
            await _safe_edit(query, "⚠️ No team chat set yet. Open /settings → 📍 Send to and pick one.",
                             InlineKeyboardMarkup([[back]]))
            return
        if not ready:
            await _safe_edit(query, "Nothing ticked to send.", InlineKeyboardMarkup([[back]]))
            return
        lines = [f"📤 <b>Send {len(ready)} attendance message{'s' if len(ready) != 1 else ''}</b> "
                 f"to <b>{escape(label)}</b>?", ""]
        lines += [f"• {_fmt_day(r['date'])} ({r['coming']} coming)" for r in ready]
        empty = [r for r in rows if r["include"] and not r["coming"]]
        if empty:
            lines += ["", "Not sending (nobody marked coming yet): " + ", ".join(_fmt_day(r["date"]) for r in empty)]
        lines += ["", f"{_fmt_label()} · one message per training."]
        await _safe_edit(query, "\n".join(lines), InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Yes, send", callback_data=f"wk_go_{key}"), back,
        ]]))
        return

    elif action == "go":
        _SENDING.add(key)
        try:
            await _safe_edit(query, "⏳ Sending…")
            results, label, sent = await _send_week(context.bot, start, data, user)
        finally:
            _SENDING.discard(key)
        await _safe_edit(query, _results_text(results, label, sent))
        return

    elif action == "skip":
        await _safe_edit(query, "⏭ <b>Skip this week?</b> Nothing will be sent for these trainings.",
                         InlineKeyboardMarkup([[
                             InlineKeyboardButton("⏭ Yes, skip", callback_data=f"wk_skipok_{key}"),
                             InlineKeyboardButton("↩️ Back",     callback_data=f"wk_back_{key}"),
                         ]]))
        return

    elif action == "skipok":
        when = datetime.now(SGT).strftime("%a %-d %b %H:%M")
        db.set_setting(f"wk_status_{key}", f"skipped|{_who(user)}|{when}")
        _log(user, "week skipped", key)

    text, markup = _week_card(start, data)
    await _safe_edit(query, text, markup)


async def _weekly_job(bot_obj, now: datetime) -> None:
    """Weekly mode: on the weekly day/time, card (ask) or auto-send next Mon–Sun."""
    day = int(_cfg(SET_WEEK_DAY))
    hour, minute = _cfg_time(SET_WEEK_TIME)
    if now.weekday() != day or (now.hour, now.minute) < (hour, minute):
        return
    start = now.date() + timedelta(days=1)
    key   = _week_key(start)
    if db.get_setting(WEEKLY_DONE_KEY) == key or _throttled("weekly", now):
        return

    try:
        data = _fetch_week(start, fresh=True)
    except Exception as e:
        logger.warning("Weekly job sheet read failed: %s", e)
        _retry_later("weekly", now)
        return
    db.set_setting(WEEKLY_DONE_KEY, key)

    if not data:
        _log(None, "weekly check", "no trainings in the sheet next week — nothing sent")
        return
    if _week_status(key):
        return  # someone already handled this week via /week

    targets = _ic_targets()
    if _cfg(SET_SEND_MODE) == "auto":
        results, label, sent = await _send_week(bot_obj, start, data, None)
        summary = "🤖 <b>Auto-sent this week's attendance</b>\n\n" + _results_text(results, label, sent)
        for uid in targets:
            await _try_dm(bot_obj, uid, summary, parse_mode="HTML")
        return

    text, markup = _week_card(start, data)
    text = f"👋 <b>Weekly attendance time!</b>\n\n{text}"
    ok = 0
    for uid in targets:
        ok += await _try_dm(bot_obj, uid, text, parse_mode="HTML", reply_markup=markup)
    _log(None, "weekly card sent", f"to {ok}/{len(targets)} IC(s)"
         + ("" if ok == len(targets) else " — the rest must /start the bot first"))


# ──────────────────────────────────────────────────────────────
# IC — /settings (buttons only)
# ──────────────────────────────────────────────────────────────

def _settings_view(sub: str = "main") -> tuple[str, InlineKeyboardMarkup]:
    mode  = _cfg(SET_SCHEDULE)
    ask   = _cfg(SET_SEND_MODE) == "ask"
    back  = InlineKeyboardButton("↩️ Back", callback_data="cfg_main")

    if sub == "sched":
        day = WEEKDAYS[int(_cfg(SET_WEEK_DAY))]
        kb = [
            [InlineKeyboardButton(f"{'🔘' if mode == 'weekly' else '⚪️'} Weekly — every {day}, whole week at once",
                                  callback_data="cfg_sched_weekly")],
            [InlineKeyboardButton(f"{'🔘' if mode == 'daily' else '⚪️'} Day before each training",
                                  callback_data="cfg_sched_daily")],
            [InlineKeyboardButton(f"{'🔘' if mode == 'off' else '⚪️'} Off — I'll send manually",
                                  callback_data="cfg_sched_off")],
            [back],
        ]
        return "📅 <b>When should I send attendance?</b>", InlineKeyboardMarkup(kb)

    if sub == "auto":
        return ("🤖 <b>Switch to automatic?</b>\n\nMessages will go out on schedule with "
                "<b>no confirm step</b>. ICs still get a summary afterwards."), InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Yes, automatic", callback_data="cfg_mode_auto"), back,
                ]])

    if sub == "dest":
        dest = _cfg(SET_DEST)
        kb = [
            [InlineKeyboardButton(f"{'🔘' if dest == 'group' else '⚪️'} {_team_chat_label()}",
                                  callback_data="cfg_dest_group")],
            [InlineKeyboardButton(f"{'🔘' if dest == 'dm' else '⚪️'} 💬 My DM with the bot (I'll forward it)",
                                  callback_data="cfg_dest_dm")],
            [InlineKeyboardButton("🔄 Pick a different group/channel", callback_data="cfg_dest_pick")],
            [back],
        ]
        return "📍 <b>Where should attendance messages go?</b>", InlineKeyboardMarkup(kb)

    # main
    if mode == "weekly":
        when = (f"Every {WEEKDAYS[int(_cfg(SET_WEEK_DAY))]} at {_hhmm(SET_WEEK_TIME)} — "
                "all of next week's trainings at once")
    elif mode == "daily":
        when = f"The day before each training at {_hhmm(SET_POST_TIME)}"
    else:
        when = "Off — only when you use /week or /blast"
    if ask:
        how = ("Ask first — ICs get a card and tap 📤 Send" if mode != "daily"
               else f"Ask first — ICs get a heads-up at {_hhmm(SET_HEADS_TIME)} and can tap ❌ No")
    else:
        how = "Automatic — sends by itself, no confirm"
    dest = _dest_label_generic()
    text = "\n".join([
        "⚙️ <b>Attendance settings</b>",
        "",
        f"📅 <b>When:</b> {escape(when)}",
        f"🔘 <b>How:</b> {escape(how)}",
        f"📋 <b>Format:</b> {_fmt_label()}",
        f"📍 <b>Send to:</b> {escape(dest)}",
        "",
        "<i>Tap a button to change it. Times are set by the main IC.</i>",
    ])
    kb = [
        [InlineKeyboardButton({"weekly": "📅 When: Weekly ▸", "daily": "📅 When: Day before ▸",
                               "off": "📅 When: Off ▸"}[mode] if mode in ("weekly", "daily", "off")
                              else "📅 When ▸", callback_data="cfg_sched")],
        [InlineKeyboardButton("🔘 How: Ask first → switch to Auto" if ask else "🔘 How: Auto → switch to Ask first",
                              callback_data="cfg_mode")],
        [InlineKeyboardButton("📋 Format: Normal → switch to Position" if _cfg(SET_FORMAT) != "pos"
                              else "🧩 Format: Position → switch to Normal", callback_data="cfg_fmt")],
        [InlineKeyboardButton("📍 Send to ▸", callback_data="cfg_dest")],
        [InlineKeyboardButton("✅ Done", callback_data="cfg_done")],
    ]
    return text, InlineKeyboardMarkup(kb)


def _chat_picker_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup([
        [KeyboardButton("👥 Pick a group", request_chat=KeyboardButtonRequestChat(
            request_id=1, chat_is_channel=False, bot_is_member=True, request_title=True))],
        [KeyboardButton("📢 Pick a channel", request_chat=KeyboardButtonRequestChat(
            request_id=2, chat_is_channel=True, bot_is_member=True, request_title=True))],
        [KeyboardButton("✖️ Never mind")],
    ], resize_keyboard=True, one_time_keyboard=True)


@ic_only
async def cmd_settings(update: Update, _context: ContextTypes.DEFAULT_TYPE):
    text, markup = _settings_view()
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


async def callback_settings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user  = query.from_user
    if not db.is_ic_or_master(user.id):
        await query.answer("🔒 IC or master access required.", show_alert=True)
        return
    action = (query.data or "").removeprefix("cfg_")
    toast  = None
    sub    = "main"

    if action == "open":
        await query.answer()
        text, markup = _settings_view()
        await context.bot.send_message(query.message.chat_id, text, parse_mode="HTML", reply_markup=markup)
        return
    if action == "done":
        await query.answer("✅ Saved")
        await _safe_edit(query, f"✅ <b>Settings saved.</b>\n\n{escape(_next_auto_text())}")
        return

    if action in ("sched", "dest"):
        sub = action
    elif action.startswith("sched_"):
        new = action.removeprefix("sched_")
        if new in ("weekly", "daily", "off"):
            db.set_setting(SET_SCHEDULE, new)
            _log(user, "schedule changed", new)
            toast = "✅ Saved"
    elif action == "mode":
        if _cfg(SET_SEND_MODE) == "ask":
            sub = "auto"
        else:
            db.set_setting(SET_SEND_MODE, "ask")
            _log(user, "send mode changed", "ask first")
            toast = "✅ Ask first"
    elif action == "mode_auto":
        db.set_setting(SET_SEND_MODE, "auto")
        _log(user, "send mode changed", "automatic")
        toast = "✅ Automatic"
    elif action == "fmt":
        new = "norm" if _cfg(SET_FORMAT) == "pos" else "pos"
        db.set_setting(SET_FORMAT, new)
        _log(user, "format changed", _fmt_label(new))
        toast = f"✅ {_fmt_label(new)}"
    elif action == "dest_dm":
        db.set_setting(SET_DEST, "dm")
        db.set_setting(SET_DEST_DM, str(user.id))
        _log(user, "destination changed", "DM with the bot")
        toast = "✅ Your DM"
    elif action in ("dest_group", "dest_pick"):
        if action == "dest_group" and _default_reminder_chat():
            db.set_setting(SET_DEST, "group")
            _log(user, "destination changed", _team_chat_label())
            toast = "✅ Team chat"
        elif query.message.chat.type != "private":
            await query.answer("Open /settings in your DM with me to pick a chat.", show_alert=True)
            return
        else:
            await query.answer()
            await context.bot.send_message(
                query.message.chat_id,
                "👇 Tap a button below and choose the team group or channel.\n"
                "<i>I need to already be in it (for channels: as an admin who can post).</i>",
                parse_mode="HTML", reply_markup=_chat_picker_keyboard(),
            )
            return

    await query.answer(toast)
    text, markup = _settings_view(sub)
    await _safe_edit(query, text, markup)


async def handle_chat_shared(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """The IC picked a chat from the 👥/📢 picker in /settings."""
    msg  = update.message
    user = update.effective_user
    role = db.get_role(user.id)
    if role not in ("ic", "master"):
        return
    shared  = msg.chat_shared
    chat_id = shared.chat_id
    title   = getattr(shared, "title", None)
    try:
        await context.bot.send_message(chat_id, "🔔 This chat will now get the training attendance posts.")
    except Exception as e:
        logger.error("Chat picker: cannot post to %s: %s", chat_id, e)
        await msg.reply_text(
            f"⚠️ I couldn't post there: {e}\n"
            "Add me to that chat (for channels: as an admin with 'Post messages'), then pick it again.",
            reply_markup=_ic_keyboard(role),
        )
        return
    if not title:
        try:
            title = (await context.bot.get_chat(chat_id)).title
        except Exception:
            title = None
    _save_team_chat(chat_id, title, user)
    await msg.reply_text(
        f"✅ Attendance will go to <b>{escape(title or str(chat_id))}</b>.",
        parse_mode="HTML", reply_markup=_ic_keyboard(role),
    )
    text, markup = _settings_view()
    await msg.reply_text(text, parse_mode="HTML", reply_markup=markup)


async def handle_never_mind(update: Update, _context: ContextTypes.DEFAULT_TYPE):
    role = db.get_role(update.effective_user.id)
    await update.message.reply_text("👍 No change.", reply_markup=_ic_keyboard(role))


# ──────────────────────────────────────────────────────────────
# IC — /cancel (or restore) a training by date
# ──────────────────────────────────────────────────────────────

async def _cancel_picker() -> tuple[str, InlineKeyboardMarkup]:
    sessions = _sheets.get_upcoming_sessions(
        SHEET_ID, SHEET_NAME, SHEET_CREDS, limit=ATTENDANCE_PICKER_SESSION_LIMIT, today=_today_sgt(),
    )
    kb = []
    for s in sessions:
        ds = s["date"].strftime("%d/%m/%Y")
        label = f"{_fmt_day(s['date'])} · {s['venue']} · {s['time']}".strip(" ·")
        if db.has_cleared_training(ds):
            label = f"🚫 {_fmt_day(s['date'])} (cancelled — tap to restore)"
        kb.append([InlineKeyboardButton(label, callback_data=f"cxl_pick_{_dkey(s['date'])}")])
    kb.append([InlineKeyboardButton("✖️ Close", callback_data="cxl_close")])
    text = ("🚫 <b>Cancel a training</b>\n\nWhich one?" if sessions
            else "No upcoming trainings in the sheet.")
    text += "\n\n<i>Tip: hiding the date column in the sheet also cancels it.</i>"
    return text, InlineKeyboardMarkup(kb)


@ic_only
async def cmd_cancel(update: Update, _context: ContextTypes.DEFAULT_TYPE):
    """Pick an upcoming training to cancel (or restore). /clear does the same."""
    if not _sheets_enabled:
        await update.message.reply_text("❌ Google Sheets integration is not enabled.")
        return
    try:
        text, markup = await _cancel_picker()
    except Exception as e:
        logger.error("Sheet session fetch error in /cancel: %s", e)
        await update.message.reply_text(f"❌ Couldn't read sheet: {e}")
        return
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


async def callback_cancel(update: Update, _context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user  = query.from_user
    if not db.is_ic_or_master(user.id):
        await query.answer("🔒 IC or master access required.", show_alert=True)
        return
    await query.answer()
    data = query.data or ""
    if data == "cxl_close":
        await _safe_edit(query, "Closed.")
        return
    if data == "cxl_back":
        try:
            text, markup = await _cancel_picker()
        except Exception as e:
            await _safe_edit(query, f"❌ Couldn't read sheet: {escape(str(e))}")
            return
        await _safe_edit(query, text, markup)
        return

    m = re.fullmatch(r"cxl_(pick|yes|undo)_(\d{8})", data)
    if not m:
        await _safe_edit(query, "❌ Invalid button.")
        return
    action = m.group(1)
    d  = datetime.strptime(m.group(2), "%d%m%Y").date()
    ds = d.strftime("%d/%m/%Y")
    back = InlineKeyboardButton("↩️ Back", callback_data="cxl_back")

    if action == "pick":
        if db.has_cleared_training(ds):
            await _safe_edit(query, f"♻️ <b>{_fmt_day(d)}</b> is cancelled. Restore it?",
                             InlineKeyboardMarkup([[
                                 InlineKeyboardButton("♻️ Yes, restore", callback_data=f"cxl_undo_{m.group(2)}"), back,
                             ]]))
        else:
            await _safe_edit(
                query,
                f"🚫 <b>Cancel training on {_fmt_day(d)}?</b>\n\n"
                "• No attendance will be sent for it (weekly card or day-before)\n"
                "• Nothing is posted to the team — tell them yourself if needed\n"
                "• You can restore it later in /cancel",
                InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Yes, cancel it", callback_data=f"cxl_yes_{m.group(2)}"), back,
                ]]),
            )
        return

    if action == "yes":
        db.cancel_date(ds)
        _log(user, "training cancelled", _fmt_day(d))
        await _safe_edit(query, f"🚫 Cancelled <b>{_fmt_day(d)}</b>. It'll be skipped everywhere.",
                         InlineKeyboardMarkup([[back]]))
        return

    db.restore_date(ds)
    _log(user, "training restored", _fmt_day(d))
    await _safe_edit(query, f"♻️ Restored <b>{_fmt_day(d)}</b>.", InlineKeyboardMarkup([[back]]))


# ──────────────────────────────────────────────────────────────
# MASTER — /admin panel (only the main IC sees this)
# ──────────────────────────────────────────────────────────────

_LOG_PAGE = 15
_TIME_KEYS = {"card": SET_WEEK_TIME, "post": SET_POST_TIME, "heads": SET_HEADS_TIME}
_TIME_NAMES = {"card": "Weekly card", "post": "Day-before post", "heads": "IC heads-up (day-before mode)"}
_TIME_CHOICES = ["07:00", "08:00", "09:00", "10:00", "12:00", "14:00",
                 "15:00", "17:00", "18:00", "19:00", "20:00", "21:00"]


def _admin_view(sub: str = "home", arg: Optional[str] = None) -> tuple[str, InlineKeyboardMarkup]:
    home = InlineKeyboardButton("↩️ Back", callback_data="adm_home")

    if sub == "logs":
        offset = int(arg or 0)
        total  = db.count_logs()
        rows   = db.get_logs(_LOG_PAGE, offset)
        lines  = [f"📜 <b>Activity log</b> ({offset + 1}–{offset + len(rows)} of {total})", ""]
        for r in rows:
            detail = (r["detail"] or "")[:140]
            lines.append(f"<code>{escape(r['ts'][5:])}</code> {escape(r['username'] or '?')} — "
                         f"<b>{escape(r['action'])}</b>" + (f": {escape(detail)}" if detail else ""))
        if not rows:
            lines.append("Nothing logged yet.")
        nav = []
        if offset + _LOG_PAGE < total:
            nav.append(InlineKeyboardButton("◀ Older", callback_data=f"adm_logs_{offset + _LOG_PAGE}"))
        if offset > 0:
            nav.append(InlineKeyboardButton("Newer ▶", callback_data=f"adm_logs_{max(0, offset - _LOG_PAGE)}"))
        return "\n".join(lines), InlineKeyboardMarkup([nav, [home]] if nav else [[home]])

    if sub == "ics":
        ics = [r for r in db.list_auth() if r["role"] == "ic"]
        lines = ["👥 <b>ICs</b>", ""]
        lines += [f"🔑 @{escape(r['username'] or str(r['user_id']))}" for r in ics] or ["No ICs — scheduled DMs come to you."]
        lines += ["", "Add one: <code>/addic @username</code> (keeps the others)"]
        kb = [[InlineKeyboardButton(f"❌ Remove @{r['username'] or r['user_id']}",
                                    callback_data=f"adm_rmic_{r['user_id']}")] for r in ics]
        return "\n".join(lines), InlineKeyboardMarkup(kb + [[home]])

    if sub == "rmic":
        name = _username_for(int(arg))
        return f"❌ <b>Remove {escape(name)} as IC?</b>", InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Yes, remove", callback_data=f"adm_rmicok_{arg}"),
            InlineKeyboardButton("↩️ Back",        callback_data="adm_ics"),
        ]])

    if sub == "times":
        day = WEEKDAYS[int(_cfg(SET_WEEK_DAY))]
        text = "\n".join([
            "⏰ <b>Times</b> (Singapore time)", "",
            f"Weekly card: <b>{day} {_hhmm(SET_WEEK_TIME)}</b>",
            f"Day-before post: <b>{_hhmm(SET_POST_TIME)}</b>",
            f"IC heads-up (day-before mode): <b>{_hhmm(SET_HEADS_TIME)}</b>", "",
            "<i>Custom minute: /settime card 18:30</i>",
        ])
        kb = [
            [InlineKeyboardButton(f"📅 Weekly day: {day}", callback_data="adm_day")],
            [InlineKeyboardButton(f"🕐 Weekly card: {_hhmm(SET_WEEK_TIME)}", callback_data="adm_t_card")],
            [InlineKeyboardButton(f"🕒 Day-before post: {_hhmm(SET_POST_TIME)}", callback_data="adm_t_post")],
            [InlineKeyboardButton(f"🔔 IC heads-up: {_hhmm(SET_HEADS_TIME)}", callback_data="adm_t_heads")],
            [home],
        ]
        return text, InlineKeyboardMarkup(kb)

    if sub == "day":
        kb = [[InlineKeyboardButton(WEEKDAYS[i][:3], callback_data=f"adm_dset_{i}") for i in range(0, 4)],
              [InlineKeyboardButton(WEEKDAYS[i][:3], callback_data=f"adm_dset_{i}") for i in range(4, 7)],
              [InlineKeyboardButton("↩️ Back", callback_data="adm_times")]]
        return "📅 <b>Which day should the weekly card go out?</b>", InlineKeyboardMarkup(kb)

    if sub == "t":
        cur = _hhmm(_TIME_KEYS[arg])
        btns = [InlineKeyboardButton(("• " if t == cur else "") + t,
                                     callback_data=f"adm_tset_{arg}_{t.replace(':', '')}") for t in _TIME_CHOICES]
        kb = [btns[i:i + 4] for i in range(0, len(btns), 4)] + [[InlineKeyboardButton("↩️ Back", callback_data="adm_times")]]
        return f"🕐 <b>{_TIME_NAMES[arg]}</b> — pick a time", InlineKeyboardMarkup(kb)

    # home
    ics  = [f"@{r['username']}" if r["username"] else str(r["user_id"]) for r in db.list_auth() if r["role"] == "ic"]
    last = db.get_logs(1, 0)
    last_line = (f"<code>{escape(last[0]['ts'][5:])}</code> {escape(last[0]['username'] or '?')} — "
                 f"{escape(last[0]['action'])}") if last else "nothing yet"
    text = "\n".join([
        "👑 <b>Main IC panel</b> — only you can see this.", "",
        f"<b>Next:</b> {escape(_next_auto_text())}",
        f"<b>How:</b> {'ask first' if _cfg(SET_SEND_MODE) == 'ask' else 'automatic'} · "
        f"<b>Format:</b> {_fmt_label()}",
        f"<b>ICs:</b> {escape(', '.join(ics)) if ics else 'none (DMs come to you)'}",
        f"<b>Last activity:</b> {last_line}",
    ])
    kb = [
        [InlineKeyboardButton("📜 Activity log", callback_data="adm_logs_0"),
         InlineKeyboardButton("👥 ICs",          callback_data="adm_ics")],
        [InlineKeyboardButton("⏰ Times",        callback_data="adm_times"),
         InlineKeyboardButton("🩺 Check sheet",  callback_data="adm_sheet")],
        [InlineKeyboardButton("⚙️ Team settings", callback_data="cfg_open")],
    ]
    return text, InlineKeyboardMarkup(kb)


@master_only
async def cmd_admin(update: Update, _context: ContextTypes.DEFAULT_TYPE):
    text, markup = _admin_view()
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


@master_only
async def cmd_logs(update: Update, _context: ContextTypes.DEFAULT_TYPE):
    text, markup = _admin_view("logs", "0")
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


@master_only
async def cmd_settime(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args or []
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", args[1]) if len(args) == 2 else None
    if not m or args[0] not in _TIME_KEYS:
        await update.message.reply_text(
            "Usage: `/settime card|post|heads HH:MM`\n"
            "card = weekly card, post = day-before post, heads = IC heads-up\n"
            "Example: `/settime card 18:30`",
            parse_mode="Markdown",
        )
        return
    value = f"{int(m.group(1)):02d}:{m.group(2)}"
    db.set_setting(_TIME_KEYS[args[0]], value)
    _log(update.effective_user, "time changed", f"{_TIME_NAMES[args[0]]} → {value}")
    await update.message.reply_text(f"✅ {_TIME_NAMES[args[0]]} set to {value}.")


async def callback_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user  = query.from_user
    if db.get_role(user.id) != "master":
        await query.answer("🔒 Main IC only.", show_alert=True)
        return
    data  = (query.data or "").removeprefix("adm_")
    toast = None
    view: tuple = ("home",)

    if data in ("home", "ics", "times", "day"):
        view = (data,)
    elif m := re.fullmatch(r"logs_(\d+)", data):
        view = ("logs", m.group(1))
    elif m := re.fullmatch(r"rmic_(\d+)", data):
        view = ("rmic", m.group(1))
    elif m := re.fullmatch(r"rmicok_(\d+)", data):
        uid = int(m.group(1))
        name = _username_for(uid)
        if db.remove_ic_by_user_id(uid):
            _log(user, "IC removed", name)
            await _set_commands_for(context.bot, uid, None)
            toast = f"✅ Removed {name}"
        view = ("ics",)
    elif m := re.fullmatch(r"t_(card|post|heads)", data):
        view = ("t", m.group(1))
    elif m := re.fullmatch(r"tset_(card|post|heads)_(\d{2})(\d{2})", data):
        value = f"{m.group(2)}:{m.group(3)}"
        db.set_setting(_TIME_KEYS[m.group(1)], value)
        _log(user, "time changed", f"{_TIME_NAMES[m.group(1)]} → {value}")
        toast, view = f"✅ {value}", ("times",)
    elif m := re.fullmatch(r"dset_([0-6])", data):
        db.set_setting(SET_WEEK_DAY, m.group(1))
        _log(user, "weekly day changed", WEEKDAYS[int(m.group(1))])
        toast, view = f"✅ {WEEKDAYS[int(m.group(1))]}", ("times",)
    elif data == "sheet":
        await query.answer("⏳ Checking…")
        try:
            sessions  = _sheets.get_upcoming_sessions(SHEET_ID, SHEET_NAME, SHEET_CREDS, limit=3, today=_today_sgt())
            positions = _sheets.get_positions(SHEET_ID, SHEET_POSITIONS_NAME, SHEET_CREDS)
            nxt = ", ".join(_fmt_day(s["date"]) for s in sessions) or "none found"
            tabs = _sheets.list_attendance_tabs(SHEET_ID, SHEET_NAME, SHEET_CREDS)
            text = (f"🩺 <b>Sheet OK</b>\n\nYear tabs: {escape(', '.join(tabs)) or 'none found'}\nNext trainings: {nxt}\n"
                    f"Positions tab: {len(positions)} players in {len(set(positions.values()))} groups")
        except Exception as e:
            text = f"🩺 <b>Sheet problem</b>\n\n<code>{escape(str(e))}</code>"
        await _safe_edit(query, text, InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Back", callback_data="adm_home")]]))
        return

    await query.answer(toast)
    text, markup = _admin_view(*view)
    await _safe_edit(query, text, markup)


# ──────────────────────────────────────────────────────────────
# MAIN
# ──────────────────────────────────────────────────────────────

_CMDS_EVERYONE = [
    BotCommand("start",         "Welcome message + status"),
    BotCommand("help",          "Commands for your role"),
    BotCommand("guide",         "How this bot works"),
    BotCommand("attendance",    "Pick a session and view attendance"),
    BotCommand("attendancepos", "Attendance grouped by position"),
    BotCommand("acceptic",      "Accept a pending IC handover"),
]
_CMDS_IC = _CMDS_EVERYONE + [
    BotCommand("week",            "This week's attendance — tick, preview, send"),
    BotCommand("settings",        "When, where & which format"),
    BotCommand("cancel",          "Cancel or restore a training"),
    BotCommand("blast",           "Send one training's attendance now"),
    BotCommand("sheetattendance", "Full breakdown for a date"),
    BotCommand("training",        "Manually create a training session"),
    BotCommand("reminderchat",    "Use this chat as the team chat"),
    BotCommand("alias",           "Map a sheet name to a display name"),
    BotCommand("unalias",         "Remove a name alias"),
    BotCommand("handover",        "Hand over IC role to someone"),
    BotCommand("listic",          "List IC and master users"),
]
_CMDS_MASTER = _CMDS_IC + [
    BotCommand("admin",    "Main IC panel: logs, ICs, times"),
    BotCommand("logs",     "Activity log"),
    BotCommand("addic",    "Add an IC (keeps the others)"),
    BotCommand("settime",  "Set a job time: card|post|heads HH:MM"),
    BotCommand("removeic", "Revoke IC access from a user"),
]


async def _set_commands_for(bot_obj, user_id: int, role: Optional[str]) -> None:
    """Per-user "/" menu so ICs and the master see their extra commands. Never raises."""
    scope = BotCommandScopeChat(chat_id=user_id)
    try:
        if role == "master":
            await bot_obj.set_my_commands(_CMDS_MASTER, scope=scope)
        elif role == "ic":
            await bot_obj.set_my_commands(_CMDS_IC, scope=scope)
        else:
            await bot_obj.delete_my_commands(scope=scope)
    except Exception as e:
        logger.info("Couldn't set commands for %s (they may not have started the bot): %s", user_id, e)


async def post_init(app):
    """Register commands so Telegram shows autocomplete when users type /."""
    await app.bot.set_my_commands(_CMDS_EVERYONE, scope=BotCommandScopeDefault())
    for r in db.list_auth():
        await _set_commands_for(app.bot, r["user_id"], r["role"])


def main():
    db.init_db(MASTER_ID)
    logger.info("Database initialised. Master ID: %d", MASTER_ID)
    NAME_ALIASES.update(db.get_all_name_aliases())

    purged = db.purge_old_trainings(days=14)
    if purged:
        logger.info("Purged %d training record(s) older than 14 days.", purged)

    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start",       cmd_start))
    app.add_handler(CommandHandler("help",        cmd_help))
    app.add_handler(CommandHandler("guide",       cmd_guide))
    app.add_handler(CommandHandler("acceptic",    cmd_acceptic))

    app.add_handler(CommandHandler("training",      cmd_training))
    app.add_handler(CommandHandler("attendance",    cmd_attendance))
    app.add_handler(CommandHandler("attendancepos", cmd_attendancepos))

    app.add_handler(CommandHandler("alias",             cmd_alias))
    app.add_handler(CommandHandler("unalias",           cmd_unalias))

    app.add_handler(CommandHandler("week",              cmd_week))
    app.add_handler(CallbackQueryHandler(callback_week, pattern="^wk_"))
    app.add_handler(CommandHandler("settings",          cmd_settings))
    app.add_handler(CallbackQueryHandler(callback_settings, pattern="^cfg_"))
    app.add_handler(MessageHandler(filters.StatusUpdate.CHAT_SHARED, handle_chat_shared))
    app.add_handler(MessageHandler(filters.Regex(r"^✖️ Never mind$"), handle_never_mind))

    app.add_handler(CommandHandler(["cancel", "clear"], cmd_cancel))
    app.add_handler(CallbackQueryHandler(callback_cancel, pattern="^cxl_"))
    app.add_handler(CommandHandler(
        "reminderchat", cmd_reminderchat,
        filters=filters.UpdateType.MESSAGES | filters.UpdateType.CHANNEL_POST,
    ))
    app.add_handler(CommandHandler("blast",             cmd_blast))
    app.add_handler(CallbackQueryHandler(callback_blast_pick, pattern="^blast_pick_"))
    app.add_handler(CallbackQueryHandler(callback_blast_type, pattern="^blast_type_"))
    app.add_handler(CallbackQueryHandler(callback_blast_go,   pattern="^blast_(go_|no$)"))
    app.add_handler(CallbackQueryHandler(callback_autopost,   pattern="^autopost_"))
    app.add_handler(CommandHandler("listic",            cmd_listic))
    app.add_handler(CommandHandler("handover",          cmd_handover))
    app.add_handler(CallbackQueryHandler(callback_handover, pattern="^ho_"))
    app.add_handler(CommandHandler("removeic",          cmd_removeic))

    app.add_handler(CommandHandler("admin",             cmd_admin))
    app.add_handler(CommandHandler("logs",              cmd_logs))
    app.add_handler(CommandHandler("addic",             cmd_addic))
    app.add_handler(CommandHandler("settime",           cmd_settime))
    app.add_handler(CallbackQueryHandler(callback_admin, pattern="^adm_"))

    app.add_handler(CommandHandler("sheetattendance",   cmd_sheetattendance))
    app.add_handler(CallbackQueryHandler(callback_attendance_pick, pattern="^att_pick_"))
    app.add_handler(CallbackQueryHandler(callback_attpos_pick,    pattern="^attpos_pick_"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_attendance))

    if _sheets_enabled:
        # One tick a minute; _scheduler_tick reads the in-bot schedule/time
        # settings, so changes in /settings or /admin apply without a redeploy.
        app.job_queue.run_repeating(_scheduler_tick, interval=60, first=20)
        logger.info("Scheduler running (mode: %s).", _cfg(SET_SCHEDULE))

    # Open the health endpoint when PORT is set (Render web service + keep-alive pings)
    start_health_server()

    logger.info("smuHBLogs is running.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
