"""Fake Telegram + fake sheet harness for smuHBLogs. Run: python3 harness.py"""
import os, sys, asyncio, tempfile, re
from datetime import date, datetime, timedelta
from types import SimpleNamespace as NS

os.environ["BOT_TOKEN"] = "x"
os.environ["DB_PATH"] = tempfile.mktemp(suffix=".db")
os.environ["MASTER_ID"] = "1"
os.environ["SHEET_CREDS"] = "fake"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import sheets
from zoneinfo import ZoneInfo
SGT = ZoneInfo("Asia/Singapore")

# ── fake sheet: trainings Tue/Thu/Sat after a reference Sunday ──
SUNDAY = date(2026, 11, 29)
def _p(): return {"status": "present"}
SESSIONS = {
    SUNDAY + timedelta(days=2): ("MPSH", "7:30pm", {"Ally": _p(), "Ruhan": {"status": "late", "reason": "work", "eta": "8"}, "Bob": {"status": "absent"}}),
    SUNDAY + timedelta(days=4): ("Jurong", "8pm", {"Ally": _p(), "Eunice": _p()}),
    SUNDAY + timedelta(days=6): ("MPSH", "9am", {"Ally": {"status": "no response"}}),  # nobody coming
}
SHEET_CALLS = {"n": 0}
def _sd(d):
    v, t, a = SESSIONS[d]
    return {"date": d, "venue": v, "time": t, "attendance": dict(a)}
def get_sessions_in_range(_i, _n, _c, start, end):
    SHEET_CALLS["n"] += 1
    return [_sd(d) for d in sorted(SESSIONS) if start <= d <= end]
def get_attendance(_i, _n, _c, d):
    SHEET_CALLS["n"] += 1
    return _sd(d) if d in SESSIONS else None
def get_upcoming_sessions(_i, _n, _c, limit=3, today=None):
    today = today or date.today()
    return [{"date": d, "venue": SESSIONS[d][0], "time": SESSIONS[d][1]} for d in sorted(SESSIONS) if d >= today][:limit]
def get_positions(*a):
    return {"Ally": "Centers", "Eunice": "Wingers", "Ruhan": "Pivots"}
sheets.get_sessions_in_range = get_sessions_in_range
sheets.get_attendance = get_attendance
sheets.get_upcoming_sessions = get_upcoming_sessions
sheets.get_positions = get_positions
sheets.list_attendance_tabs = lambda *a: ["Jan - Dec 2026", "Jan-Dec 2027"]

import bot as B
import database as db

# freeze "today" for pickers
B._today_sgt = lambda: SUNDAY

# ── fake telegram ──
SENT = []   # (chat_id, text, markup)
class FakeBot:
    username = "smuHBLogsBot"
    async def send_message(self, chat_id, text, parse_mode=None, reply_markup=None, **kw):
        if chat_id == 999:
            raise Exception("Forbidden: bot is not a member")
        SENT.append((chat_id, text, reply_markup))
        return NS(message_id=len(SENT))
    async def get_chat(self, ref):
        return NS(id=-100555, title="SMU HB Channel")
    async def set_my_commands(self, *a, **k): pass
    async def delete_my_commands(self, *a, **k): pass
BOT = FakeBot()

class Msg:
    def __init__(self, user, chat_type="private", text="", chat_id=None, chat_shared=None):
        self.from_user = user; self.text = text; self.chat_shared = chat_shared
        self.chat_id = chat_id or user.id
        self.chat = NS(id=self.chat_id, type=chat_type, title="Team Group", CHANNEL="channel")
        self.reply_to_message = None
        self.replies = []
    async def reply_text(self, text, parse_mode=None, reply_markup=None, **kw):
        m = Msg(self.from_user, chat_id=self.chat_id); m.text = text; m.markup = reply_markup
        self.replies.append(m); SENT.append((self.chat_id, text, reply_markup))
        m.edit_text = m._edit
        return m
    async def _edit(self, text, parse_mode=None, reply_markup=None, **kw):
        self.text = text; self.markup = reply_markup
        SENT.append((self.chat_id, "[edit] " + text, reply_markup))

class Query:
    def __init__(self, user, data, chat_id=None, chat_type="private"):
        self.from_user = user; self.data = data
        self.message = Msg(user, chat_type=chat_type, chat_id=chat_id)
        self.answers = []; self.text = None; self.markup = None
    async def answer(self, text=None, show_alert=False):
        self.answers.append(text)
    async def edit_message_text(self, text, parse_mode=None, reply_markup=None, **kw):
        self.text = text; self.markup = reply_markup

def user(uid, uname): return NS(id=uid, username=uname, first_name=uname)
def ctx(args=None): return NS(bot=BOT, args=args or [])
def cmd_update(u, text="", chat_type="private", chat_id=None, chat_shared=None):
    m = Msg(u, chat_type=chat_type, text=text, chat_id=chat_id, chat_shared=chat_shared)
    return NS(message=m, effective_message=m, effective_user=u, effective_chat=m.chat), m
def cb_update(u, data, chat_type="private"):
    q = Query(u, data, chat_type=chat_type)
    return NS(callback_query=q, effective_user=u), q
def buttons(markup):
    if not markup: return []
    return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]

async def press(u, data, chat_type="private"):
    upd, q = cb_update(u, data, chat_type)
    pfx = data.split("_")[0]
    handler = {"wk": B.callback_week, "cfg": B.callback_settings, "cxl": B.callback_cancel,
               "adm": B.callback_admin, "ho": B.callback_handover, "autopost": B.callback_autopost}.get(pfx)
    if data.startswith("blast_pick_"): handler = B.callback_blast_pick
    elif data.startswith("blast_type_"): handler = B.callback_blast_type
    elif data.startswith("blast_go_") or data == "blast_no": handler = B.callback_blast_go
    await handler(upd, ctx())
    return q

def check(cond, label):
    print(("  ✅ " if cond else "  ❌ FAIL ") + label)
    if not cond:
        global FAILS; FAILS += 1
FAILS = 0
