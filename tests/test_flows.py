import asyncio, re
# Run from the repo root: python3 tests/test_flows.py  (needs requirements.txt installed)
from html.parser import HTMLParser
from datetime import datetime, timedelta
from harness import *

ALLOWED = {"b", "i", "s", "code", "u", "a", "pre"}
class TagCheck(HTMLParser):
    def __init__(self): super().__init__(); self.stack = []; self.bad = []
    def handle_starttag(self, t, a):
        if t not in ALLOWED: self.bad.append(t)
        self.stack.append(t)
    def handle_endtag(self, t):
        if not self.stack or self.stack.pop() != t: self.bad.append("/" + t)
def html_ok(text):
    p = TagCheck(); p.feed(text); return not p.bad and not p.stack and not re.search(r"&(?![a-z]+;|#\d+;)", text)

async def main():
    db.init_db(1)
    master = user(1, "llys"); jo = user(2, "joanne"); kim = user(3, "kim"); rando = user(9, "rando")

    print("1. Handover: master adds IC with a link")
    upd, m = cmd_update(master); await B.cmd_addic(upd, ctx(["@joanne"]))
    check("Hand IC to @joanne" in m.replies[-1].text and html_ok(m.replies[-1].text), "confirm card shown")
    q = await press(master, "ho_yes_joanne")
    check("t.me/smuHBLogsBot?start=acceptic" in q.text, "share link given")
    upd, m = cmd_update(jo); await B.cmd_start(upd, ctx(["acceptic"]))
    check("wants to make you an IC" in m.replies[-1].text, "accept card via deep link")
    q = await press(jo, "ho_accept")
    check(db.get_role(2) == "ic" and "You're now an IC" in q.text, "jo is IC")
    check(any(c == 1 and "accepted" in t for c, t, _ in SENT), "master notified")
    q = await press(rando, "ho_yes_rando")
    check(q.answers[-1] and "🔒" in q.answers[-1], "non-IC can't start handover")

    print("2. Settings + native chat picker")
    upd, m = cmd_update(jo); await B.cmd_settings(upd, ctx())
    txt = m.replies[-1].text
    check("Every Sunday at 12:00" in txt and "no team chat set" in txt and html_ok(txt), "defaults: weekly Sunday 12:00, no chat")
    q = await press(jo, "cfg_dest_pick")
    check(SENT[-1][2].keyboard[0][0].request_chat is not None, "picker keyboard sent")
    upd, m = cmd_update(jo, chat_shared=NS(chat_id=-100777, title="SMU HB Group"))
    await B.handle_chat_shared(upd, ctx())
    check(db.get_setting("reminder_chat") == "-100777" and B._cfg(B.SET_DEST) == "group", "team chat saved")
    check(any(c == -100777 for c, _, _ in SENT), "test post in team chat")
    upd, m = cmd_update(jo, chat_shared=NS(chat_id=999, title="Nope"))
    await B.handle_chat_shared(upd, ctx())
    check(db.get_setting("reminder_chat") == "-100777" and "couldn't post" in m.replies[-1].text, "bad chat rejected, old kept")
    q = await press(jo, "cfg_dest_pick", chat_type="group")
    check(q.answers and q.answers[-1] and "DM" in q.answers[-1], "picker refused outside DM")

    print("3. Sunday job → card to ICs only")
    SENT.clear()
    now = datetime(2026, 11, 29, 11, 59, tzinfo=SGT)
    await B._weekly_job(BOT, now); check(not SENT, "nothing before 12:00")
    now = datetime(2026, 11, 29, 12, 1, tzinfo=SGT)
    await B._weekly_job(BOT, now)
    cards = [(c, t, mk) for c, t, mk in SENT if "Weekly attendance time" in t]
    check(len(cards) == 1 and cards[0][0] == 2, "card DM'd to jo (IC), not master")
    c, t, mk = cards[0]
    print("     ---\n     " + t.replace("\n", "\n     ") + "\n     ---")
    check(html_ok(t), "card HTML valid")
    btns = buttons(mk)
    check(("📤 Send 2 messages", "wk_ask_20261130") in btns, "Send 2 (Sat has nobody coming)")
    n0 = len(SENT); await B._weekly_job(BOT, now + timedelta(minutes=5))
    check(len(SENT) == n0, "job doesn't re-prompt")

    print("4. Card buttons")
    key = "20261130"
    q = await press(jo, f"wk_tog_{key}_03122026")
    check(("📤 Send 1 message", f"wk_ask_{key}") in buttons(q.markup) and "⬜ Thu 3 Dec" in q.text, "toggle Thu off")
    q = await press(jo, f"wk_tog_{key}_03122026")
    check(("📤 Send 2 messages", f"wk_ask_{key}") in buttons(q.markup), "toggle back on")
    n0 = len(SENT); q = await press(jo, f"wk_prev_{key}")
    prev = SENT[n0:]
    check(len(prev) == 4 and "Preview" in prev[0][1] and prev[1][1].startswith("Attendance 01/12/26"), "preview: header + 2 msgs + fresh card")
    check(all(c == 2 for c, _, _ in prev), "preview stays in jo's chat")
    check(db.get_attendance_rows(db.get_training_by_date("01/12/2026")["id"]) == [] if db.get_training_by_date("01/12/2026") else True, "preview writes nothing")
    q = await press(jo, f"wk_fmt_{key}")
    check(B._cfg(B.SET_FORMAT) == "pos" and "By position" in q.text, "format → position")
    q = await press(jo, f"wk_ask_{key}")
    check("Send 2 attendance messages" in q.text and "SMU HB Group" in q.text and "Sat 5 Dec" in q.text, "confirm screen names dest + skipped Sat")
    check(html_ok(q.text), "confirm HTML valid")
    n0 = len(SENT); q = await press(jo, f"wk_go_{key}")
    posts = [(c, t) for c, t, _ in SENT[n0:]]
    check(len(posts) == 2 and all(c == -100777 for c, _ in posts), "2 posts to team chat")
    print("     ---\n     " + posts[0][1].replace("\n", "\n     ") + "\n     ---")
    check("CBs (1)" in posts[0][1] and "Location: MPSH" in posts[0][1], "position format used")
    check("Done!" in q.text and "Sat 5 Dec — nobody marked coming" in q.text, "result summary")
    q = await press(jo, f"wk_go_{key}")
    check("already done" in (q.answers[-1] or "") and len(SENT) == n0 + 2, "double tap → no resend")
    check("Reopen" in str(buttons(q.markup)), "done card offers Reopen")

    print("5. No double-post from day-before job")
    db.set_setting(B.SET_SCHEDULE, "daily")
    n0 = len(SENT); await B._auto_attendance_job(BOT, datetime(2026, 11, 30, 15, 1, tzinfo=SGT))
    check(len(SENT) == n0, "Tue already sent → daily job silent")

    print("6. Cancel / restore")
    upd, m = cmd_update(jo); await B.cmd_cancel(upd, ctx())
    check(any("Thu 3 Dec" in b for b, _ in buttons(m.replies[-1].markup)), "picker lists sessions")
    q = await press(jo, "cxl_pick_03122026"); check("Cancel training on Thu 3 Dec" in q.text, "confirm")
    q = await press(jo, "cxl_yes_03122026"); check(db.has_cleared_training("03/12/2026"), "cancelled")
    q = await press(jo, "cxl_back"); check(any("🚫 Thu 3 Dec" in b for b, _ in buttons(q.markup)), "shows 🚫")
    q = await press(jo, "cxl_pick_03122026"); check("Restore" in q.text, "restore offered")
    q = await press(jo, "cxl_undo_03122026"); check(not db.has_cleared_training("03/12/2026"), "restored")
    db.cancel_date("03/12/2026")

    print("7. Next week via /week, DM destination, cancelled shown")
    SESSIONS[SUNDAY + timedelta(days=9)] = ("MPSH", "7:30pm", {"Ally": {"status": "present"}})
    db.set_setting(B.SET_DEST, "dm"); db.set_setting(B.SET_FORMAT, "norm")
    B._today_sgt = lambda: SUNDAY + timedelta(days=3)  # Wed → /week starts today
    upd, m = cmd_update(jo); await B.cmd_week(upd, ctx())
    card = m.replies[-1]
    check("🚫 <s>Thu 3 Dec" in card.text and "📨 already sent" not in card.text.split("Thu")[0][-5:], "cancelled Thu shown")
    check("DM with me" in card.text, "dest shown as DM")
    ask = [d for _, d in buttons(card.markup) if d.startswith("wk_ask")]
    check(len(ask) == 1, "Send button present (Tue 8 Dec)")
    k2 = ask[0].split("_")[2]
    q = await press(jo, f"wk_cx_{k2}_03122026"); check("cancelled" in (q.answers[-1] or ""), "tapping cancelled explains")
    n0 = len(SENT); q = await press(jo, f"wk_go_{k2}")
    check([c for c, _, _ in SENT[n0:]] == [2], "sent to jo's DM only")

    print("8. Auto weekly mode")
    db.set_setting(B.SET_SCHEDULE, "weekly"); db.set_setting(B.SET_SEND_MODE, "auto"); db.set_setting(B.SET_DEST, "group")
    for d in list(SESSIONS): SESSIONS.pop(d)
    nxt = date(2026, 12, 6)
    SESSIONS[nxt + timedelta(days=3)] = ("MPSH", "7pm", {"Ally": {"status": "present"}})
    n0 = len(SENT); await B._weekly_job(BOT, datetime(2026, 12, 6, 12, 0, tzinfo=SGT))
    out = SENT[n0:]
    check(out[0][0] == -100777 and out[0][1].startswith("Attendance 09/12/26"), "auto-sent to group")
    check(any(c == 2 and "Auto-sent" in t for c, t, _ in out), "IC got summary")
    db.set_setting(B.SET_SEND_MODE, "ask")

    print("9. Main IC panel")
    upd, m = cmd_update(jo); await B.cmd_admin(upd, ctx())
    check("Master access required" in m.replies[-1].text, "IC can't open /admin")
    q = await press(jo, "adm_logs_0"); check("Main IC only" in (q.answers[-1] or ""), "IC can't press admin buttons")
    upd, m = cmd_update(master); await B.cmd_admin(upd, ctx())
    check("Main IC panel" in m.replies[-1].text and html_ok(m.replies[-1].text), "master panel")
    q = await press(master, "adm_logs_0"); print("     ---\n     " + q.text.replace("\n", "\n     ") + "\n     ---")
    check("week sent" in q.text and html_ok(q.text), "log shows sends")
    q = await press(master, "adm_tset_card_1800"); check(B._hhmm(B.SET_WEEK_TIME) == "18:00", "time set by button")
    q = await press(master, "adm_dset_5"); check(B._cfg(B.SET_WEEK_DAY) == "5", "day set")
    upd, m = cmd_update(master); await B.cmd_settime(upd, ctx(["post", "16:45"]))
    check(B._hhmm(B.SET_POST_TIME) == "16:45", "/settime")
    q = await press(master, "adm_sheet"); check("Sheet OK" in q.text, "sheet check")
    q = await press(master, "adm_rmic_2"); check("Remove @joanne" in q.text, "remove confirm")
    q = await press(master, "adm_rmicok_2"); check(db.get_role(2) is None, "jo removed")
    db.set_ic(2, "joanne")

    print("10. /blast with confirm")
    db.set_setting(B.SET_DEST, "group")
    B._today_sgt = lambda: date(2026, 12, 6)
    upd, m = cmd_update(jo); await B.cmd_blast(upd, ctx())
    q = await press(jo, "blast_pick_09122026"); q = await press(jo, "blast_type_09122026_pos")
    check("<b>🧩 By position</b> attendance for <b>Wed 9 Dec</b>" in q.text, "confirm step")
    n0 = len(SENT); q = await press(jo, "blast_no"); check(len(SENT) == n0 and "nothing sent" in q.text, "cancel sends nothing")
    q = await press(jo, "blast_go_09122026_pos"); check(SENT[-1][0] == -100777 and "Sent" in q.text, "go sends")

    print("11. Daily mode with heads-up No")
    db.set_setting(B.SET_SCHEDULE, "daily")
    SESSIONS[date(2026, 12, 10)] = ("MPSH", "7pm", {"Ally": {"status": "present"}})
    n0 = len(SENT); await B._ic_reminder_job(BOT, datetime(2026, 12, 9, 9, 5, tzinfo=SGT))
    hu = [t for c, t, _ in SENT[n0:] if c == 2]
    check(hu and "Training tomorrow" in hu[0] and html_ok(hu[0]), "heads-up DM")
    q = await press(jo, "autopost_no_20261210")
    n0 = len(SENT); await B._auto_attendance_job(BOT, datetime(2026, 12, 9, 16, 50, tzinfo=SGT))
    check(len(SENT) == n0, "No → not posted")
    SESSIONS[date(2026, 12, 11)] = ("MPSH", "7pm", {"Ally": {"status": "present"}})
    await B._auto_attendance_job(BOT, datetime(2026, 12, 10, 16, 50, tzinfo=SGT))
    check(SENT[-1][0] == -100777 and "11/12/26" in SENT[-1][1], "next day posts normally")
    calls = SHEET_CALLS["n"]
    for i in range(30): await B._auto_attendance_job(BOT, datetime(2026, 12, 10, 17, i, tzinfo=SGT))
    check(SHEET_CALLS["n"] == calls, "per-minute tick doesn't re-read sheet")

    print("12. IC→IC handover replaces ICs; texts render")
    db.set_ic(3, "kim")
    upd, m = cmd_update(jo); await B.cmd_handover(upd, ctx(["@newbie"]))
    check("current ICs lose access" in m.replies[-1].text, "warns about replacing")
    await press(jo, "ho_yes_newbie"); newbie = user(4, "newbie")
    await press(newbie, "ho_accept")
    check(db.get_role(4) == "ic" and db.get_role(2) is None and db.get_role(3) is None and db.get_role(1) == "master", "roles correct")
    for fn, u in ((B.cmd_start, master), (B.cmd_help, master), (B.cmd_guide, newbie), (B.cmd_start, rando), (B.cmd_help, rando)):
        upd, m = cmd_update(u); await fn(upd, ctx())
        check(html_ok(m.replies[-1].text), f"{fn.__name__} as {u.username} HTML ok")
    upd, m = cmd_update(rando); await B.cmd_help(upd, ctx())
    check("/admin" not in m.replies[-1].text and "/week" not in m.replies[-1].text, "viewer help hides IC/admin")
    for v in ("home", "ics", "times", "day"):
        t, _ = B._admin_view(v); check(html_ok(t), f"admin {v} HTML ok")
    for v in ("main", "sched", "dest", "auto"):
        t, _ = B._settings_view(v); check(html_ok(t), f"settings {v} HTML ok")
    longest = max(len(d) for _, d in buttons(B._settings_view("main")[1]))
    check(all(len(d.encode()) <= 64 for c in [B._admin_view("t", "heads")[1], B._admin_view("times")[1]] for _, d in buttons(c)), "callback data ≤ 64 bytes")

    import harness; print(f"\n{'ALL PASSED' if harness.FAILS == 0 else f'{harness.FAILS} FAILED'}")

asyncio.run(main())
