# smuHBLogs Bot — Dev Guidelines for Claude

## After every code change, always update these two things

### 1. `/help` command (`cmd_help` in bot.py)
- Add any new command to the correct section: **Anyone**, **Training**, or **Admin**
- Remove or rename commands that are changed or deleted
- Keep descriptions short (one line, action-oriented: what it does, not how it works)
- IC-only commands go inside the `if is_ic:` block; master-only go inside `if role == "master":`

### 2. The docstring at the top of `bot.py`
- The `Commands` block at the top of the file is the developer-facing reference
- Mirror any additions/removals from `/help` here too

---

## Command design rules

**Check existing functions:**
- If modified one function, ensure all related functions or similar functions are modified to use the new function properly, without error. Example: `/attendance` and `/attendancepos` share the sheet-picker flow.
- always ensure all functions are working with every change

**Be consistent with existing patterns:**
- `/attendance`, `/attendancepos`, and `/blast` show a date-picker keyboard with 7 upcoming sessions
- Callback data prefixes must be unique: `att_pick_`, `attpos_pick_`, `clear_`, `blast_pick_`, `blast_type_`, etc.
- IC-only commands use the `@ic_only` decorator
- Master-only commands check `role == "master"` inside the handler

**Message format conventions:**
- Attendance messages: plain text, no markdown (sent via `edit_message_text` without `parse_mode`)
- Status/confirmation messages: Markdown, prefixed with emoji (✅ ❌ ⏳ ℹ️)
- Help and plan messages: HTML (`parse_mode="HTML"`)
- Always include `Location:` and `Time:` at the bottom of attendance-style messages

**Error handling:**
- Sheet fetch failures → show `❌ Couldn't read sheet: {e}`, log with `logger.error`
- No data found → friendly message explaining what's missing and what to do next
- Permission failures → `🔒 IC or master access required.`


---

## Environment variables

| Variable           | Default          | Purpose                              |
|--------------------|------------------|--------------------------------------|
| `BOT_TOKEN`        | —                | Telegram bot token (required)        |
| `MASTER_ID`        | `605114234`      | Telegram user ID of the master       |
| `SHEET_ID`         | team workbook ID | Google Sheets spreadsheet ID         |
| `SHEET_NAME`       | `Jan - Dec 2026` | Fallback attendance tab, only used if no tab title has a year (year tabs are auto-detected) |
| `SHEET_POSNAME`    | `Positions`      | Tab name for the positions roster    |
| `SHEET_CREDS`      | `service_account.json` | Path or raw JSON for GCP creds |
| `DATABASE_URL`     | —                | Postgres URI (Supabase); when set, used instead of SQLite |
| `DB_PATH`          | `hblogs.db`      | SQLite file path (local dev only)    |
| `PORT`             | —                | If set, serves an HTTP health endpoint (Render/uptime pings) |
| `WEEKLY_POST_TIME` | `12:00`          | Default time (SGT) of the weekly card (day defaults to Sunday) |
| `ATTENDANCE_POST_TIME` | `15:00`      | Default time (SGT) of the day-before attendance post |
| `IC_REMINDER_TIME` | `09:00`          | Default time (SGT) of the day-before heads-up DM to ICs |

The three times are only **defaults** — the main IC overrides them in-bot
(`/admin → Times` or `/settime`), stored in the `settings` table.

Storage backend: `database.py` uses Postgres when `DATABASE_URL` is set, SQLite otherwise.
Deployment: see `deploy/DEPLOY.md` (Render free tier + Supabase + UptimeRobot).

---

## Sheet layouts (read-only)

### Attendance sheets (one tab per year)
Tabs whose title matches `Jan … Dec YYYY` (e.g. `Jan - Dec 2026`, `Jan-Dec 2027`;
spacing/dash optional, regex `_YEAR_TAB_RE` in sheets.py) are found automatically.
Each date is read from the tab for **its** year, and a header like `2 Jan, Fri`
takes its year from the tab title (so old Jan columns in last year's tab are never
read as next January). Ranges/pickers that cross New Year read both tabs. Other
tabs (Positions, "Extra Training days", …) are ignored. One metadata call returns
every tab's title + hidden columns. A new year needs **no code change** — just
add a tab named `Jan - Dec 2028`.

Each year tab:
| Row (0-based) | Content |
|---|---|
| 0 | Instructions / header text |
| 1 | Venue per session column |
| 2 | Date headers e.g. `17 Mar, Tues` |
| 3 | Warmup/report times |
| 4+ | Player name (col A), attendance per date column |

Cell values: `1` = present, `0` = absent, `1 (late, work, 8pm)` = late, `tbc` = TBC, blank = no response.
Hidden (or collapsed) date columns = no training that day; `sheets.py` skips them.

### Positions roster (`SHEET_POSNAME` / "Positions" tab)
Columnar layout — one column of player names per position group. Title/note
rows may sit above the header row; the parser scans the first 10 rows for the
first row with ≥2 header-like cells (non-blank, non-numeric, not `No.`):
| Row | Content |
|---|---|
| top | Optional title/note rows (merged cells — ignored) |
| header | Group headers, e.g. `LEFT-BACK`, `No.`, `CENTERS`, `No.`, `RIGHT-BACK`, `WINGERS`, `PIVOTS`, `KEEPERS` |
| below | Player names under each group header (`No.` columns / numeric cells skipped) |

Groups and their display order come straight from the headers (title-cased) —
new/renamed groups in the sheet need no code changes — **except** the back
columns (`LEFT-BACK`/`CENTERS`/`RIGHT-BACK`, see `_CB_SOURCE_LABELS` in
bot.py), which are merged into one `CBs` section in `/attendancepos` output,
members listed in roster column order (all L, then C, then R). Members of
every group are listed in roster order, not attendance-sheet order. A legacy
fallback still parses the old row layout (col A = name, col B = position,
data from row 5). Rows named `Total` are ignored in both the roster and the
attendance tab.

---

## Current commands at a glance

### Anyone
- `/start` — welcome + status (`/start acceptic` deep link opens the IC accept card)
- `/help` — commands for your role
- `/guide` — plain-language "how this bot works" (uses live settings)
- `/attendance` — pick from the next 7 sessions (view attendance)
- `/attendancepos` — same 7-session picker, grouped by position
- `/acceptic` — accept a pending IC handover (Accept/Decline buttons)

### IC-only (Training)
- `/week` — this week's trainings in ONE card: tap a session to include ✅/skip ⬜, 👀 Preview, 🔁 format, 📤 Send N → ✅ Yes. One message per training. On the weekly day it shows next week; other days, the 7 days from today.
- `/settings` — buttons only: **When** (weekly / day before / off), **How** (ask first / automatic, with confirm before switching to auto), **Format** (normal / by position), **Send to** (team chat / "my DM with the bot" / pick a different group-channel via Telegram's native chat picker)
- `/cancel` (alias `/clear`) — pick an upcoming date → confirm → cancelled; pick a 🚫 one → restore
- `/blast` — pick session → normal/position → confirm → sends now to the configured destination
- `/training [DD/MM/YYYY] [venue] [time]` — manually create a training session (optional)
- `/sheetattendance [DD/MM/YYYY]` — full breakdown for a specific date
- `/reminderchat [@channel | -100id]` — set the team chat from inside it (or by reference from a PM); `/settings → Send to` is the easier way

### IC-only (Admin)
- `/alias [sheet_name] as [display_name]` — map a sheet name to a display name; `/alias` alone lists all
- `/unalias [sheet_name]` — remove a name alias
- `/handover @username` — confirm → bot gives a `t.me/<bot>?start=acceptic` link → they tap Accept. IC→IC handover removes current ICs on accept (master unaffected)
- `/listic` — list IC/master users

### Master-only (the "main IC")
- `/admin` — panel: 📜 activity log (paged), 👥 ICs (remove with confirm), ⏰ times (weekly day + three times, button grid), 🩺 sheet check, ⚙️ team settings
- `/logs` — activity log
- `/addic @username` — same link flow as handover but keeps existing ICs
- `/settime card|post|heads HH:MM` — custom time (card = weekly card, post = day-before post, heads = IC heads-up)
- `/removeic @username` — revoke IC access

The `/` command menu is per-role (`BotCommandScopeChat` per IC/master, set at startup and on accept/remove).

---

## Scheduling

One job, `_scheduler_tick`, runs **every minute** and reads the mode/times from
the settings table (so changes apply without a redeploy). Each sub-job is gated
by its time and a "done" marker, so restarts catch up but never repeat, and the
sheet is read at most once per job per day (10-min retry throttle on sheet errors).

| `schedule_mode` | What happens |
|---|---|
| `weekly` (default) | On `weekly_day` at `weekly_time` (default Sun 12:00): **ask** → DM every IC (master if none) the week card for next Mon–Sun; **auto** → send it all, DM ICs a summary. Marker `weekly_prompted_for` = week start. No trainings → nothing sent, just logged. |
| `daily` | **ask** → heads-up DM at `ic_reminder_time` with ✅ Yes / ❌ No (`autopost_*`; No sets `auto_post_skip_for`). At `daily_post_time` the day-before post goes out (marker `daily_checked_for`). **auto** → no heads-up. |
| `off` | Nothing automatic; `/week` and `/blast` still work. |

**Destination** (`dest`): `group` → `settings.reminder_chat` (title in `reminder_chat_title`); `dm` → the DM of whoever taps Send, or for automatic sends the IC who chose DM mode (`dest_dm_user`).
**Format** (`msg_format`): `norm` / `pos`, used by every automatic and weekly send.

**No double posts:** every send path (week card, day-before, `/blast`) sets `training.attendance_pos_sent_at`. The day-before job skips sent trainings; the week card shows them as "📨 already sent" and un-ticks them by default.
Week card state: `wk_sel_<YYYYMMDD>` (JSON toggles), `wk_status_<YYYYMMDD>` (`sent|@who|when|n` or `skipped|…`; "🔄 Reopen" clears it).

**Cancellation semantics:** the sheet is the source of truth — no column, or a **hidden** column, = no training (session pickers, `/week`, all jobs). `/cancel` marks every record for the date `status='cleared'` (or inserts a cleared placeholder); a cleared row suppresses that date everywhere until restored, even if the sheet still has the column.
- Forwarding an `Attendance DD/MM/YY` message to the bot auto-creates a training + attendance

**Activity log:** `_log(user, action, detail)` → `activity_log` table (newest 500 kept). Log every send, settings/time change, cancel/restore, handover and job outcome. Only the master can view it.

**Callback prefixes:** `att_pick_`, `attpos_pick_`, `blast_pick_`, `blast_type_`, `blast_go_`/`blast_no`, `autopost_`, `wk_`, `cfg_`, `cxl_`, `adm_`, `ho_`.
