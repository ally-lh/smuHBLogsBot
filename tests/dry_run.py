"""
Dry run: what will the bot send between now and the next weekly card?

Nothing goes to Telegram (messages are printed) and the real database is NOT
touched (a throwaway SQLite file is used). The Google Sheet is read for real
(read-only) unless --fake is given.

  python3 tests/dry_run.py            # real sheet, ICs taken from --ics
  python3 tests/dry_run.py --fake     # built-in fake sheet (one hidden column)

Options:
  --ics yilachua,denbeedoo   IC usernames to pretend exist (default: these two)
  --from "2026-11-30 21:45"  simulated deploy time (default: now, SGT)
"""
import argparse, os, re, sys, asyncio, tempfile
from types import SimpleNamespace as NS

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(REPO)
sys.path.insert(0, REPO)

ap = argparse.ArgumentParser()
ap.add_argument("--fake", action="store_true")
ap.add_argument("--ics", default="yilachua,denbeedoo")
ap.add_argument("--from", dest="start")
args = ap.parse_args()

from dotenv import load_dotenv
load_dotenv(os.path.join(REPO, ".env"))
os.environ.update(BOT_TOKEN="dry:run", DATABASE_URL="", DB_PATH=tempfile.mktemp(suffix=".db"))
creds = os.environ.get("SHEET_CREDS", "")
if not creds.strip().startswith("{") and not os.path.exists(creds or "service_account.json"):
    alt = os.path.join(REPO, "Smuhb Bot IAM Admin.json")
    if os.path.exists(alt):
        os.environ["SHEET_CREDS"] = alt
import logging; logging.disable(logging.WARNING)

from datetime import datetime, timedelta, date
import sheets
if args.fake:
    # Same layout as the real tab: row 1 venue, row 2 date, row 3 time, row 4+ players.
    # Same layout as the real tabs: row 1 venue, row 2 date, row 3 time, row 4+ players.
    _TABS = {
        "Jan - Dec 2026": [["instructions"], ["", "MPSH", "MPSH", "Jurong", "MPSH", "Old"],
                           ["", "8 Dec, Tue", "9 Dec, Wed", "10 Dec, Thu", "12 Dec, Sat", "2 Jan, Fri"],
                           ["", "7:30pm", "7:30pm", "8pm", "7.45am", "OLD 2026 DATA"],
                           ["Ally", "1", "1", "1", "", "1"], ["Ruhan", "1 (late, work, 8pm)", "0", "1", "", "1"],
                           ["Eunice", "0(class)", "1", "1", "tbc", "1"], ["Total", "2", "2", "3", "0", "3"]],
        "Jan-Dec 2027":   [["instructions"], ["", "MPSH", "DELTA"], ["", "2 Jan, Sat", "4 Jan, Mon"],
                           ["", "7.45AM", "6.45PM"], ["Ally", "1", "1"], ["Ruhan", "", "1"], ["Eunice", "1", "0"]],
    }
    _HIDDEN = {"Jan - Dec 2026": [2]}   # 9 Dec column hidden
    def _fake_open(*_a):
        meta = {"sheets": [{"properties": {"sheetId": n, "title": t}, "data": [{"startColumn": 0, "columnMetadata":
                [{"hiddenByUser": True} if i in _HIDDEN.get(t, []) else {} for i in range(10)]}]}
                for n, t in enumerate(_TABS)]}
        return NS(fetch_sheet_metadata=lambda params=None: meta,
                  values_get=lambda rng: {"values": _TABS[rng.strip("'").replace("''", "'")]})
    sheets._open_spreadsheet = _fake_open
    sheets.get_positions = lambda *a: {"Ally": "CENTERS".title(), "Eunice": "Wingers", "Ruhan": "Pivots"}

import bot as B
import database as db

SGT = B.SGT
NOW = [datetime.strptime(args.start, "%Y-%m-%d %H:%M").replace(tzinfo=SGT) if args.start else datetime.now(SGT)]
class _DT(datetime):
    @classmethod
    def now(cls, tz=None): return NOW[0]
B.datetime = _DT

ic_names = [u.strip().lstrip("@") for u in args.ics.split(",") if u.strip()]
NAMES = {B.MASTER_ID: "YOU (master)", -1001: "TEAM CHAT"}
db.init_db(B.MASTER_ID)
for i, u in enumerate(ic_names):
    db.set_ic(1001 + i, u); NAMES[1001 + i] = f"@{u}"
db.set_setting("reminder_chat", "-1001")

SENT = []
def _show(head, text, markup=None):
    print(f"\n  {head}")
    for line in re.sub(r"<[^>]+>", "", text).splitlines():
        print("     │ " + line)
    if markup is not None and hasattr(markup, "inline_keyboard"):
        print("     │ buttons: " + "  ".join(f"[{b.text}]" for r in markup.inline_keyboard for b in r))

class FakeBot:
    username = "smuHBLogsBot"
    async def send_message(self, chat_id, text, parse_mode=None, reply_markup=None, **k):
        SENT.append((chat_id, text, reply_markup))
        _show(f"📨 [{NOW[0]:%a %d %b %H:%M}] → {NAMES.get(chat_id, chat_id)}", text, reply_markup)
    async def set_my_commands(self, *a, **k): pass
    async def delete_my_commands(self, *a, **k): pass
BOT = FakeBot()


async def main():
    print(f"Mode: {B._cfg(B.SET_SCHEDULE)} / {B._cfg(B.SET_SEND_MODE)} / {B._fmt_label()}  ·  ICs: {', '.join('@'+u for u in ic_names)}")
    print(f"Sheet: {'FAKE (2026 + 2027 tabs, 9 Dec hidden)' if args.fake else B.SHEET_NAME}")
    try:
        sessions = B._sheets.get_upcoming_sessions(B.SHEET_ID, B.SHEET_NAME, B.SHEET_CREDS, limit=10, today=NOW[0].date())
    except Exception as e:
        print(f"\n❌ Couldn't read the sheet: {e}"); return
    print("Visible upcoming trainings (hidden columns already skipped): "
          + (", ".join(B._fmt_day(s["date"]) for s in sessions) or "none"))

    run = B._next_weekly_run(NOW[0])
    print(f"\n=== A. Deployed at {NOW[0]:%a %d %b %H:%M} — every scheduler check until {run + timedelta(minutes=10):%a %d %b %H:%M} ===")
    t, end = NOW[0], run + timedelta(minutes=10)
    while t <= end:
        NOW[0] = t
        await B._scheduler_tick(NS(bot=BOT))
        t += timedelta(minutes=1) if abs((t - run).total_seconds()) < 900 else timedelta(minutes=15)
    if not SENT:
        print("\n  (nothing sent — no visible trainings in that week)")
        return

    card = next((s for s in SENT if s[2] is not None and "Weekly attendance" in s[1]), None)
    if not card:
        return
    key = next((b.callback_data for r in card[2].inline_keyboard for b in r if b.callback_data.startswith("wk_ask_")), "")
    if not key:
        print("\n  (card has no Send button — nothing ticked/nobody coming)"); return
    key = key.split("_")[2]
    who = NS(id=1001, username=ic_names[0] if ic_names else "ic", first_name="ic")
    print(f"\n=== B. {NAMES.get(1001, 'IC')} taps 📤 Send, then ✅ Yes ===")
    for data in (f"wk_ask_{key}", f"wk_go_{key}"):
        async def answer(*a, **k): pass
        async def edit(text, **k): _show("✏️  card now shows:", text, k.get("reply_markup"))
        q = NS(from_user=who, data=data, message=NS(chat_id=1001, chat=NS(type="private")),
               answer=answer, edit_message_text=edit)
        await B.callback_week(NS(callback_query=q, effective_user=who), NS(bot=BOT, args=[]))

asyncio.run(main())
