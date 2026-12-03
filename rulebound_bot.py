import io
import json
import os
import re
import threading
from datetime import datetime, time as dtime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

from sqlalchemy import delete, func, inspect, select
from sqlalchemy import text as sa_text
from telegram import BotCommand
from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup as Markup
from telegram import Update
from telegram.error import BadRequest
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

from models import (Answer, Base, Checklist, Condition, Instrument, Reminder, RunSession,
                    SessionLocal, Stage, engine, now)
from seed_data import AFTER_MESSAGE, CHECKLIST_NAME, DEFAULT_PAIRS, STAGES

OWNER = int(os.environ["OWNER_ID"])
TZ = ZoneInfo(os.getenv("TZ_NAME", "America/New_York"))
LEAD_MIN = 30  # heads-up before red folder news

# Fixed daily alerts (Mon-Fri), times in TZ_NAME. EDIT THESE.
DAILY_ALERTS = [
    ("01:30", "Check the charts"),
    ("02:00", "Check the charts"),
    ("02:30", "Check the charts"),
    ("03:00", "Check the charts"),
    ("03:30", "Check the charts"),
    ("04:00", "Check the charts"),
    ("04:30", "Check the charts"),
    ("06:30", "Check the charts"),
    ("07:00", "Check the charts"),
    ("07:30", "Check the charts"),
    ("08:00", "Check the charts"),
    ("08:30", "Check the charts"),
    ("09:00", "Check the charts"),
    ("09:30", "Check the charts"),
    ("10:00", "Check the charts"),
    ("10:30", "Check the charts"),
    ("11:00", "Check the charts"),
    ("11:30", "Check the charts"),
    ("12:00", "Check the charts"),
]

PAD = "\u2800" * 30  # invisible padding that widens short messages

HELP = (
    "/run – run checklist\n"
    "/news – red folder news alert\n"
    "/reminders – view/delete alerts\n"
    "/recheck – final questions\n"
    "/aftermessage – edit post-checklist message\n"
    "/export – download checklist\n\n"
    "/addpair - add a pair\n"
    "/delpair - delete a pair\n"
)


def is_owner(update: Update) -> bool:
    return update.effective_user.id == OWNER


def aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------- seeding ----------
def seed():
    with SessionLocal() as db:
        if not db.scalar(select(Checklist).where(Checklist.user_id == OWNER)):
            cl = Checklist(user_id=OWNER, name=CHECKLIST_NAME, after_message=AFTER_MESSAGE)
            db.add(cl)
            db.flush()
            for si, (sname, items) in enumerate(STAGES):
                st = Stage(user_id=OWNER, checklist_id=cl.id, name=sname, position=si)
                db.add(st)
                db.flush()
                for ci, (txt, kind, sev) in enumerate(items):
                    db.add(Condition(user_id=OWNER, stage_id=st.id, text=txt, position=ci,
                                     red_flag=(kind == "R"),
                                     on_fail="hard_stop" if sev == "H" else "flag"))
        if not db.scalar(select(Instrument).where(Instrument.user_id == OWNER)):
            for i, n in enumerate(DEFAULT_PAIRS):
                db.add(Instrument(user_id=OWNER, name=n, position=i))
        db.commit()


# ---------- checklist runner ----------
CHAIN: dict[int, int] = {}  # session id -> the previous stage's session in the same run, so Back can cross stages
MAX_RECHECK = 5  # a short list gets read; a long one gets tapped through


def conds(db, stage_id):
    return db.scalars(select(Condition).where(Condition.stage_id == stage_id, Condition.on_fail != "hidden")
                      .order_by(Condition.position)).all()


def latest(db, session_id):
    rows = db.scalars(select(Answer).where(Answer.session_id == session_id).order_by(Answer.id)).all()
    return {a.condition_id: a.passed for a in rows}  # newest row per condition wins; None = undone with Back


def answered_ids(ans):
    return {cid for cid, v in ans.items() if v is not None}


def short(txt):
    return txt.split("→")[0].strip()[:45]


class Out:
    """Sends or edits bot messages; a photo message can't be edited into text, so it is replaced."""

    def __init__(self, msg, edit=None):
        self.msg, self.edit = msg, edit  # edit: the callback query, when editing in place

    async def edit_message_text(self, txt, reply_markup=None, image=None):
        msg = self.msg
        if self.edit and not image and not msg.photo:
            await self.edit.edit_message_text(txt, reply_markup=reply_markup)
            return
        if image:
            try:
                await msg.chat.send_photo(photo=image, caption=txt, reply_markup=reply_markup)
            except BadRequest as exc:
                # A photo id only works for the bot that received the photo (a test bot on a copy of live data
                # can't use it), and captions are capped at 1024 characters. Show the question without it.
                print(f"image not sent ({exc}); showing text only", flush=True)
                await msg.chat.send_message("(image unavailable)\n\n" + txt, reply_markup=reply_markup)
        else:
            await msg.chat.send_message(txt, reply_markup=reply_markup)
        if self.edit:
            try:
                await msg.delete()
            except Exception:
                pass


def all_recheck(db):
    """Questions marked 'recheck at end', in checklist order (hidden sections and removed questions don't count)."""
    return db.scalars(select(Condition).join(Stage, Stage.id == Condition.stage_id).where(
        Condition.user_id == OWNER, Condition.recheck.is_(True), Condition.on_fail != "hidden",
        Stage.hidden.is_not(True)).order_by(Stage.position, Condition.position)).all()


def recheck_items(db):
    return all_recheck(db)[:MAX_RECHECK]


def labels(c):
    return (c.good_label or ("Clear" if c.red_flag else "Met"),
            c.bad_label or ("Present" if c.red_flag else "Not met"))


def visible_stages(db):
    return db.scalars(select(Stage).where(Stage.user_id == OWNER, Stage.hidden.is_not(True))
                      .order_by(Stage.position)).all()


def next_stage(db, sess):
    """The next section that has at least one question (empty sections are skipped)."""
    cur = db.get(Stage, sess.stage_id)
    for s in visible_stages(db):
        if s.position > cur.position and conds(db, s.id):
            return s
    return None


def open_session(db, instrument, stage_id):
    sess = db.scalar(select(RunSession).where(
        RunSession.user_id == OWNER, RunSession.stage_id == stage_id,
        RunSession.instrument == instrument, RunSession.status == "in_progress"))
    if not sess:
        sess = RunSession(user_id=OWNER, stage_id=stage_id, instrument=instrument)
        db.add(sess)
        db.commit()
    return sess


def find_back_target(db, sess):
    """(session, condition) that Back would reopen: the last answered question before the one now showing,
    or, at the start of a section, the last answered question of the previous section in the same run."""
    cur, seen = sess, set()
    while cur is not None and cur.id not in seen:
        seen.add(cur.id)
        cs, ans = conds(db, cur.stage_id), latest(db, cur.id)
        first_open = next((c for c in cs if ans.get(c.id) is None), None)
        before = first_open.position if first_open else None
        done = [c for c in cs if ans.get(c.id) is not None and (before is None or c.position < before)]
        if done:
            return cur, done[-1]
        prev_id = CHAIN.get(cur.id)
        cur = db.get(RunSession, prev_id) if prev_id else None
    return None


def go_back(db, sess):
    """Undo the previous answer (a new row with passed=None, history stays) so it is asked again."""
    target = find_back_target(db, sess)
    if not target:
        return None
    tsess, cond = target
    db.add(Answer(user_id=OWNER, session_id=tsess.id, condition_id=cond.id, passed=None))
    if tsess.id != sess.id and sess.status == "in_progress" and not answered_ids(latest(db, sess.id)):
        sess.status, sess.ended_at = "abandoned", now()  # drop the empty next-section session
    if tsess.status != "in_progress":
        tsess.status, tsess.ended_at = "in_progress", None
    db.commit()
    return tsess


def edit_menu(c, sid):
    kind = "🚩 red flag" if c.red_flag else "✅ condition"
    fail = "🛑 hard stop" if c.on_fail == "hard_stop" else "⚠️ flag"
    rows = [[Btn("✏️ Text", callback_data=f"et:{c.id}:{sid}"), Btn("🖼 Image", callback_data=f"ei:{c.id}:{sid}")],
            [Btn("✏️ Option labels", callback_data=f"eo:{c.id}:{sid}"), Btn("💬 Replies", callback_data=f"er:{c.id}:{sid}")],
            [Btn(f"Type: {kind}", callback_data=f"tg:{c.id}:{sid}:t")],
            [Btn(f"On fail: {fail}", callback_data=f"tg:{c.id}:{sid}:s")],
            [Btn(f"🔁 Recheck at end: {'on' if c.recheck else 'off'}", callback_data=f"rc:{c.id}:{sid}")],
            [Btn("➕ Add before", callback_data=f"ad:{c.stage_id}:{c.position - 1}:{sid}"),
             Btn("➕ Add after", callback_data=f"ad:{c.stage_id}:{c.position}:{sid}")],
            [Btn("➕ Add section", callback_data=f"sc:{c.stage_id}:{sid}"),
             Btn("🗑 Remove", callback_data=f"dq:{c.id}:{sid}")]]
    if c.image_url:
        rows.append([Btn("🗑 Remove image", callback_data=f"ri:{c.id}:{sid}")])
    rows.append([Btn("⬅️ Back", callback_data=f"bk:{sid}")])
    return f"Editing:\n\n{c.text}", Markup(rows)


def replies_menu(c, sid):
    good, bad = labels(c)
    txt = (f"Replies for:\n{c.text}\n\nWhen you answer \"{good}\":\n{c.reply_good or '(none)'}\n\n"
           f"When you answer \"{bad}\":\n{c.reply_bad or '(none)'}")
    rows = [[Btn(f"✏️ Reply for {good}", callback_data=f"eg:{c.id}:{sid}:g")],
            [Btn(f"✏️ Reply for {bad}", callback_data=f"eg:{c.id}:{sid}:b")],
            [Btn("⬅️ Back", callback_data=f"em:{c.id}:{sid}")]]
    return txt, Markup(rows)


def question(cond, sess, stage_name, n, total, can_back=False):
    good, bad = labels(cond)
    ok_txt, bad_txt = "✅ " + good, ("🚩 " if cond.red_flag else "❌ ") + bad
    stop = "🛑 " if cond.on_fail == "hard_stop" else ""
    middle = ([Btn("⬅️ Back", callback_data=f"bq:{sess.id}")] if can_back else []) + \
             [Btn("✏️ Edit", callback_data=f"em:{cond.id}:{sess.id}")]
    kb = Markup([
        [Btn(ok_txt, callback_data=f"a:{sess.id}:{cond.id}:1"), Btn(bad_txt, callback_data=f"a:{sess.id}:{cond.id}:0")],
        middle,
        [Btn("Abandon", callback_data=f"x:{sess.id}")],  # its own full-width row, no emoji
    ])
    return f"{sess.instrument} · {stage_name} · {n}/{total}\n\n{stop}{cond.text}", kb


def summary(db, sess):
    stage = db.get(Stage, sess.stage_id)
    label = f"{sess.instrument} · {stage.name}"
    back = [Btn("⬅️ Back", callback_data=f"bq:{sess.id}")]
    if sess.status == "failed":
        last = db.scalars(select(Answer).where(Answer.session_id == sess.id, Answer.passed.is_(False))
                          .order_by(Answer.id.desc())).first()
        return (f"🛑 {label}: CLOSE CHARTS.\n\nStopped on:\n{db.get(Condition, last.condition_id).text}",
                Markup([back]))
    ans = latest(db, sess.id)
    flags = [c for c in conds(db, sess.stage_id) if ans.get(c.id) is False]
    nxt = next_stage(db, sess)
    go = [Btn(f"▶️ Proceed to {nxt.name}" if nxt else "▶️ Finish checklist", callback_data=f"px:{sess.id}")]
    add = [Btn("➕ Add question to this stage", callback_data=f"ad:{sess.stage_id}:e:{sess.id}")]
    if not flags:
        return f"✅ {label}: all clear.", Markup([go, back, add])
    rows = [[Btn("✅ " + short(c.text), callback_data=f"f:{sess.id}:{c.id}")] for c in flags]
    rows += [go, back, add, [Btn("Stop here", callback_data=f"x:{sess.id}")]]
    return f"⚠️ {label}: {len(flags)} open flag(s).\nTap one when it clears, or proceed anyway.", Markup(rows)


async def show_next(out, db, sess):
    cs = conds(db, sess.stage_id)
    ans = latest(db, sess.id)
    done = answered_ids(ans)  # resume = first condition with no answer yet
    nxt = next((c for c in cs if c.id not in done), None)
    if nxt is None:
        await stage_done(out, db, sess)
        return
    can_back = find_back_target(db, sess) is not None
    txt, kb = question(nxt, sess, db.get(Stage, sess.stage_id).name, cs.index(nxt) + 1, len(cs), can_back)
    await out.edit_message_text(txt, reply_markup=kb, image=nxt.image_url)


async def stage_done(out, db, sess):
    """Section finished: go straight on if nothing is flagged, otherwise show the flags and ask."""
    if sess.status == "in_progress":
        sess.status, sess.ended_at = "passed", now()
        db.commit()
    ans = latest(db, sess.id)
    if any(ans.get(c.id) is False for c in conds(db, sess.stage_id)):
        txt, kb = summary(db, sess)
        await out.edit_message_text(txt, reply_markup=kb)
    else:
        await advance(out, db, sess)


async def advance(out, db, sess):
    nxt = next_stage(db, sess)
    if nxt is None:
        await finish_checklist(out, db, sess)
        return
    new = open_session(db, sess.instrument, nxt.id)
    CHAIN[new.id] = sess.id
    await show_next(out, db, new)


async def finish_checklist(out, db, sess):
    items = recheck_items(db)
    if items:
        await show_recheck(out, db, sess, 0, 0)
        return
    cl = db.scalar(select(Checklist).where(Checklist.user_id == OWNER))
    msg = cl.after_message if cl and cl.after_message else AFTER_MESSAGE
    await out.edit_message_text(f"✅ {sess.instrument}: checklist complete.\n\n{msg}",
                                reply_markup=Markup([[Btn("Run checklist", callback_data="run")]]))


async def show_recheck(out, db, sess, i, mask):
    """Ask the marked questions again, one at a time. The state lives in the button data: i = which one,
    mask = bits of the ones already voided, so nothing is stored and a restart can't lose it."""
    items = recheck_items(db)
    if i >= len(items):
        await recheck_result(out, db, sess, items, mask)
        return
    c = items[i]
    good, bad = labels(c)
    back = f"rk:{sess.id}:{i - 1}:{mask & ~(1 << (i - 1))}" if i > 0 else f"bq:{sess.id}"
    kb = Markup([[Btn("✅ " + good, callback_data=f"rk:{sess.id}:{i + 1}:{mask}"),
                  Btn(("🚩 " if c.red_flag else "❌ ") + bad, callback_data=f"rk:{sess.id}:{i + 1}:{mask | (1 << i)}")],
                 [Btn("⬅️ Back", callback_data=back)]])
    await out.edit_message_text(f"{sess.instrument} · Recheck before you trade · {i + 1}/{len(items)}\n\n"
                                f"{c.text}\n\nCheck it again.", reply_markup=kb, image=c.image_url)


async def recheck_result(out, db, sess, items, mask):
    voided = [c for i, c in enumerate(items) if mask & (1 << i)]
    again = Btn("🔁 Recheck again", callback_data=f"rk:{sess.id}:0:0")
    if voided:
        lines = "\n".join(f"- {short(c.text)} ({labels(c)[1]})" for c in voided)
        last = len(items) - 1
        kb = Markup([[again], [Btn("⬅️ Back", callback_data=f"rk:{sess.id}:{last}:{mask & ~(1 << last)}")],
                     [Btn("Run checklist", callback_data="run")]])
        await out.edit_message_text(f"🛑 {sess.instrument}: NOT good to go.\n\nNo longer true:\n{lines}", reply_markup=kb)
        return
    cl = db.scalar(select(Checklist).where(Checklist.user_id == OWNER))
    msg = cl.after_message if cl and cl.after_message else AFTER_MESSAGE
    await out.edit_message_text(f"✅ {sess.instrument}: good to go.\n\n{msg}",
                                reply_markup=Markup([[Btn("🔁 Recheck now", callback_data=f"rk:{sess.id}:0:0")],
                                                     [Btn("Run checklist", callback_data="run")]]))


def pairs_markup(db):
    pairs = db.scalars(select(Instrument).where(Instrument.user_id == OWNER).order_by(Instrument.position)).all()
    return Markup([[Btn(p.name, callback_data=f"i:{p.id}")] for p in pairs])


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if is_owner(update):
        await update.message.reply_text(HELP)


async def cmd_run(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    with SessionLocal() as db:
        kb = pairs_markup(db)
    ctx.user_data.clear()
    await update.message.reply_text("What are you trading?" + PAD, reply_markup=kb)


# ---------- pairs ----------
def add_pair(name):
    with SessionLocal() as db:
        top = db.scalar(select(func.max(Instrument.position)).where(Instrument.user_id == OWNER))
        db.add(Instrument(user_id=OWNER, name=name[:50], position=(top if top is not None else -1) + 1))
        db.commit()


def delpair_markup(db):
    pairs = db.scalars(select(Instrument).where(Instrument.user_id == OWNER).order_by(Instrument.position)).all()
    return Markup([[Btn("🗑 " + p.name, callback_data=f"dp:{p.id}")] for p in pairs]) if pairs else None


async def cmd_addpair(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    name = " ".join(ctx.args).strip()
    if name:
        add_pair(name)
        await update.message.reply_text(f"Added {name}.")
    else:
        ctx.user_data.clear()
        ctx.user_data["await"] = "addpair"
        await update.message.reply_text("What's the pair called? Send the name.")


async def cmd_delpair(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    name = " ".join(ctx.args).strip()
    with SessionLocal() as db:
        if name:
            p = db.scalar(select(Instrument).where(Instrument.user_id == OWNER, Instrument.name.ilike(name)))
            if p:
                db.delete(p)
                db.commit()
            await update.message.reply_text(f"Removed {name}." if p else f"No pair called {name}.")
            return
        kb = delpair_markup(db)
    await update.message.reply_text("Which pair do you want to remove?" if kb else "No pairs. /addpair",
                                    reply_markup=kb)


# ---------- reminders ----------
def parse_hm(s):
    m = re.fullmatch(r"(\d{1,2})[:.]?(\d{2})", s or "")
    if not m:
        return None
    h, mi = int(m[1]), int(m[2])
    return (h, mi) if h < 24 and mi < 60 else None


def schedule(jq, r):  # one-off red folder news alert
    event = aware(r.event_at)
    heads_up = event - timedelta(minutes=r.lead_minutes)
    if heads_up > datetime.now(timezone.utc):
        jq.run_once(fire_news, when=heads_up, name=f"r{r.id}", data=(r.id, "soon"))
    if event > datetime.now(timezone.utc):
        jq.run_once(fire_news, when=event, name=f"r{r.id}", data=(r.id, "now"))


# python-telegram-bot numbers days 0 = Sunday ... 6 = Saturday, so Monday to Friday is 1-5
DAILY_DAYS = (1, 2, 3, 4, 5)


def schedule_daily(jq):
    for hhmm, msg in DAILY_ALERTS:
        h, mi = map(int, hhmm.split(":"))
        jq.run_daily(fire_daily, time=dtime(h, mi, tzinfo=TZ), days=DAILY_DAYS,
                     name=f"daily{hhmm}", data=msg)


async def fire_daily(ctx: ContextTypes.DEFAULT_TYPE):
    kb = Markup([[Btn("Run checklist", callback_data="run")]])
    await ctx.bot.send_message(OWNER, f"⏰ {ctx.job.data}", reply_markup=kb)


async def fire_news(ctx: ContextTypes.DEFAULT_TYPE):
    rid, phase = ctx.job.data
    with SessionLocal() as db:
        r = db.get(Reminder, rid)
    if not r:
        return
    when = aware(r.event_at).astimezone(TZ)
    note = f"\n{r.note}" if r.note else ""
    if phase == "soon":
        msg = f"🚨 Red folder news at {when:%H:%M} (in {r.lead_minutes} min). Don't trade around it.{note}"
    else:
        msg = f"🚨 Red folder news NOW ({when:%H:%M}). Stay out.{note}"
    await ctx.bot.send_message(OWNER, msg)


def parse_date(txt):
    today = datetime.now(TZ).date()
    txt = (txt or "").strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", txt):
            return datetime.strptime(txt, "%Y-%m-%d").date()
        m = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})", txt)  # day/month
        if m:
            d = datetime(today.year, int(m[2]), int(m[1])).date()
            return d if d >= today else d.replace(year=today.year + 1)
    except ValueError:
        pass
    return None


def add_news(jq, day, hm, note):
    event = datetime.combine(day, dtime(*hm), tzinfo=TZ)
    if event <= datetime.now(TZ):
        return None
    with SessionLocal() as db:
        r = Reminder(user_id=OWNER, kind="news", event_at=event.astimezone(timezone.utc),
                     lead_minutes=LEAD_MIN, note=note or None)
        db.add(r)
        db.commit()
        schedule(jq, r)
    return event


def news_ok(event):
    return f"🚨 Set for {event:%a %d %b %H:%M}. I'll warn you {LEAD_MIN} min before and at the time."


async def cmd_news(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    ctx.user_data.clear()
    hm = parse_hm(ctx.args[0]) if ctx.args else None
    if hm:  # quick path: /news 13:30 [note]  (today)
        event = add_news(ctx.application.job_queue, datetime.now(TZ).date(), hm, " ".join(ctx.args[1:]))
        await update.message.reply_text(news_ok(event) if event else
                                        "That time has already passed today. Use /news and pick Tomorrow or a date.")
        return
    kb = Markup([[Btn("Today", callback_data="nd:today"), Btn("Tomorrow", callback_data="nd:tomorrow")],
                 [Btn("Pick a date", callback_data="nd:other")]])
    await update.message.reply_text("When is the news?" + PAD, reply_markup=kb)


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    state, txt = ctx.user_data.get("await"), update.message.text.strip()
    if state == "edit_text":
        with SessionLocal() as db:
            c = db.get(Condition, ctx.user_data["cond"])
            c.text = txt
            db.commit()
            sess = db.get(RunSession, ctx.user_data["sess"])
            ctx.user_data.clear()
            if sess.status == "in_progress":
                await show_next(Out(update.message), db, sess)
            else:
                await update.message.reply_text("Saved.")
    elif state == "edit_opts":
        parts = [p.strip()[:30] for p in txt.split(",")]
        if len(parts) != 2 or not all(parts):
            await update.message.reply_text("Send exactly two labels separated by a comma, like: Clear, Present")
            return
        with SessionLocal() as db:
            c = db.get(Condition, ctx.user_data["cond"])
            c.good_label, c.bad_label = parts
            db.commit()
            sess = db.get(RunSession, ctx.user_data["sess"])
            ctx.user_data.clear()
            if sess.status == "in_progress":
                await show_next(Out(update.message), db, sess)
            else:
                await update.message.reply_text("Saved.")
    elif state == "add_text":
        ctx.user_data["new_text"], ctx.user_data["await"] = txt, "add_type"
        kb = Markup([[Btn("✅ Condition", callback_data="at:c"), Btn("🚩 Red flag", callback_data="at:r")],
                     [Btn("⬅️ Back", callback_data=f"bk:{ctx.user_data['sess']}")]])
        await update.message.reply_text("What kind is it?\n✅ Condition: you answer Met / Not met\n"
                                        "🚩 Red flag: you answer Clear / Present", reply_markup=kb)
    elif state == "edit_reply":
        with SessionLocal() as db:
            c = db.get(Condition, ctx.user_data["cond"])
            value = None if txt in ("-", "–") else txt
            if ctx.user_data["side"] == "g":
                c.reply_good = value
            else:
                c.reply_bad = value
            db.commit()
            sid = ctx.user_data["sess"]
            ctx.user_data.clear()
            menu, kb = replies_menu(c, sid)
            await update.message.reply_text("Saved.\n\n" + menu, reply_markup=kb)
    elif state == "sec_name":
        ctx.user_data["sec_name"], ctx.user_data["await"] = txt[:100], "sec_pos"
        with SessionLocal() as db:
            ref = db.get(Stage, ctx.user_data["ref_stage"])
            kb = Markup([[Btn(f"Before {ref.name}", callback_data="sp:b"), Btn(f"After {ref.name}", callback_data="sp:a")],
                         [Btn("⬅️ Back", callback_data=f"bk:{ctx.user_data['sess']}")]])
        await update.message.reply_text(f"Where should \"{txt[:100]}\" go?", reply_markup=kb)
    elif state == "edit_after":
        with SessionLocal() as db:
            cl = db.scalar(select(Checklist).where(Checklist.user_id == OWNER))
            cl.after_message = txt
            db.commit()
        ctx.user_data.clear()
        await update.message.reply_text("Saved. It is sent after you finish a checklist.")
    elif state == "addpair":
        add_pair(txt)
        ctx.user_data.clear()
        await update.message.reply_text(f"Added {txt}.")
    elif state == "news_date":
        day = parse_date(txt)
        if not day:
            await update.message.reply_text("Couldn't read that. Try 03/12 (day/month) or 2026-12-03.")
            return
        ctx.user_data["await"], ctx.user_data["day"] = "news_time", day.isoformat()
        await update.message.reply_text(f"{day:%a %d %b}: what time is the news? (e.g. 13:30)")
    elif state == "news_time":
        parts = txt.split(maxsplit=1)
        hm = parse_hm(parts[0])
        if not hm:
            await update.message.reply_text("Send the time like 13:30.")
            return
        day = datetime.fromisoformat(ctx.user_data["day"]).date()
        event = add_news(ctx.application.job_queue, day, hm, parts[1] if len(parts) > 1 else "")
        if not event:
            await update.message.reply_text("That time has already passed. Send another time, or /news to start over.")
            return
        ctx.user_data.clear()
        await update.message.reply_text(news_ok(event))


def reminders_view(db):
    rows = []
    for r in db.scalars(select(Reminder).where(Reminder.user_id == OWNER, Reminder.kind == "news")
                        .order_by(Reminder.id)):
        when = aware(r.event_at).astimezone(TZ)
        if when < datetime.now(TZ):
            continue
        rows.append([Btn(f"🗑 News {when:%a %d %b %H:%M}", callback_data=f"d:{r.id}")])
    head = "Daily (Mon–Fri):\n" + "\n".join(f"{t} – {m}" for t, m in DAILY_ALERTS) + "\n\n"
    if not rows:
        return head + "No news alerts set. Try /news 13:30", None
    return head + "News alerts (tap to delete):", Markup(rows)


async def cmd_reminders(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    with SessionLocal() as db:
        txt, kb = reminders_view(db)
    await update.message.reply_text(txt, reply_markup=kb)


async def on_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    if ctx.user_data.get("await") != "edit_image":
        await update.message.reply_text("To add an image: on a question tap ✏️ Edit → 🖼 Image, then send the photo.")
        return
    with SessionLocal() as db:
        c = db.get(Condition, ctx.user_data["cond"])
        c.image_url = update.message.photo[-1].file_id  # Telegram file id, not a URL
        db.commit()
        sess = db.get(RunSession, ctx.user_data["sess"])
        ctx.user_data.clear()
        if sess.status == "in_progress":
            await show_next(Out(update.message), db, sess)
        else:
            await update.message.reply_text("Image saved.")


# ---------- recheck list, after-checklist message, export ----------
def recheck_view(db):
    items = all_recheck(db)
    how = "To add one: run a stage, tap ✏️ Edit on the question, then 🔁 Recheck at end."
    if not items:
        return f"No recheck items yet. They are asked again after the last section, before you trade.\n\n{how}", None
    lines = "\n".join(f"{i}. {short(c.text)}" for i, c in enumerate(items, 1))
    kb = Markup([[Btn(f"🗑 {i}. {short(c.text)}", callback_data=f"rr:{c.id}")] for i, c in enumerate(items, 1)])
    return f"Recheck before you trade ({len(items)}/{MAX_RECHECK}):\n\n{lines}\n\nTap one to remove it. {how}", kb


async def cmd_recheck(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    with SessionLocal() as db:
        txt, kb = recheck_view(db)
    await update.message.reply_text(txt, reply_markup=kb)



async def cmd_aftermessage(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    with SessionLocal() as db:
        cl = db.scalar(select(Checklist).where(Checklist.user_id == OWNER))
        msg = cl.after_message if cl and cl.after_message else AFTER_MESSAGE
    ctx.user_data.clear()
    await update.message.reply_text(f"Sent after you finish a checklist:\n\n{msg}",
                                    reply_markup=Markup([[Btn("✏️ Edit", callback_data="ea")]]))


async def cmd_export(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Your whole checklist as a JSON file: a copy you can keep, and commit to git on purpose."""
    if not is_owner(update):
        return
    with SessionLocal() as db:
        cl = db.scalar(select(Checklist).where(Checklist.user_id == OWNER))
        stages = []
        for s in db.scalars(select(Stage).where(Stage.user_id == OWNER).order_by(Stage.position)):
            rows = db.scalars(select(Condition).where(Condition.stage_id == s.id).order_by(Condition.position))
            stages.append({"name": s.name, "position": s.position, "hidden": bool(s.hidden), "conditions": [
                {"text": c.text, "position": c.position, "red_flag": c.red_flag, "on_fail": c.on_fail,
                 "good_label": c.good_label, "bad_label": c.bad_label, "reply_good": c.reply_good,
                 "reply_bad": c.reply_bad, "recheck": bool(c.recheck), "has_image": bool(c.image_url)} for c in rows]})
        data = {"exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "checklist": cl.name if cl else None, "after_message": cl.after_message if cl else None,
                "stages": stages,
                "pairs": [p.name for p in db.scalars(select(Instrument).where(Instrument.user_id == OWNER)
                                                     .order_by(Instrument.position))]}
    buf = io.BytesIO(json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8"))
    await update.message.reply_document(document=buf, filename=f"rulebound_checklist_{datetime.now(TZ):%Y-%m-%d}.json")


# ---------- buttons ----------
def back_to(cb):
    return Markup([[Btn("⬅️ Back", callback_data=cb)]])


async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if q.from_user.id != OWNER:
        return
    out = Out(q.message, q)
    kind, *rest = q.data.split(":")
    with SessionLocal() as db:
        if kind == "i":  # pair chosen -> pick stage
            inst = db.get(Instrument, int(rest[0]))
            if not inst:
                await out.edit_message_text("That pair no longer exists. /run")
                return
            open_stages = {s.stage_id for s in db.scalars(select(RunSession).where(
                RunSession.user_id == OWNER, RunSession.status == "in_progress",
                RunSession.instrument == inst.name))}
            kb = Markup([[Btn(("> " if s.id in open_stages else "") + s.name,
                              callback_data=f"s:{inst.id}:{s.id}")] for s in visible_stages(db)])
            await out.edit_message_text(f"{inst.name} checklist: What would you like to evaluate?", reply_markup=kb)
        elif kind == "run":  # from a daily alert
            await out.edit_message_text("What are you trading?" + PAD, reply_markup=pairs_markup(db))
        elif kind == "s":  # start or resume (pair, stage)
            inst, stage_id = db.get(Instrument, int(rest[0])), int(rest[1])
            if not inst:
                await out.edit_message_text("That pair no longer exists. /run")
                return
            sess = open_session(db, inst.name, stage_id)
            CHAIN.pop(sess.id, None)  # a run started from the menu has no earlier section
            await show_next(out, db, sess)
        elif kind == "a":  # answer a condition
            sid, cid, ok = int(rest[0]), int(rest[1]), rest[2] == "1"
            sess = db.get(RunSession, sid)
            if sess.status != "in_progress":
                await out.edit_message_text("That session already ended. /run to start another.")
                return
            cond = db.get(Condition, cid)
            db.add(Answer(user_id=OWNER, session_id=sid, condition_id=cid, passed=ok))
            stop = (not ok) and cond.on_fail == "hard_stop"
            if stop:
                sess.status, sess.ended_at = "failed", now()
            db.commit()
            reply = cond.reply_good if ok else cond.reply_bad
            if reply:  # a message for this answer, then carry on
                chosen = labels(cond)[0 if ok else 1]
                kb = Markup([[Btn("Continue", callback_data=f"cn:{sid}")],
                             [Btn("⬅️ Back", callback_data=f"bq:{sid}")]])
                await out.edit_message_text(f"{short(cond.text)}\n{chosen}\n\n{reply}", reply_markup=kb)
            elif stop:
                txt, kb = summary(db, sess)
                await out.edit_message_text(txt, reply_markup=kb)
            else:
                await show_next(out, db, sess)
        elif kind == "cn":  # continue after a reply message
            sess = db.get(RunSession, int(rest[0]))
            if sess.status == "failed":
                txt, kb = summary(db, sess)
                await out.edit_message_text(txt, reply_markup=kb)
            else:
                await show_next(out, db, sess)
        elif kind == "bq":  # Back: undo the previous answer and ask it again
            sess = db.get(RunSession, int(rest[0]))
            await show_next(out, db, go_back(db, sess) or sess)
        elif kind == "px":  # proceed to the next section (used after flags are shown)
            await advance(out, db, db.get(RunSession, int(rest[0])))
        elif kind == "x":  # abandon / stop here
            sess = db.get(RunSession, int(rest[0]))
            if sess.status == "in_progress":
                sess.status, sess.ended_at = "abandoned", now()
                db.commit()
                await out.edit_message_text("⏹ Abandoned. /run to start again.")
            else:
                await out.edit_message_text("Stopped. /run to start again.")
        elif kind == "f":  # flag cleared later: new answer row, old one stays
            sid, cid = int(rest[0]), int(rest[1])
            db.add(Answer(user_id=OWNER, session_id=sid, condition_id=cid, passed=True))
            db.commit()
            txt, kb = summary(db, db.get(RunSession, sid))
            await out.edit_message_text(txt, reply_markup=kb)
        elif kind in ("em", "tg", "ri"):  # edit menu
            cid, sid = int(rest[0]), int(rest[1])
            c = db.get(Condition, cid)
            if kind == "em":
                ctx.user_data.clear()
            elif kind == "tg":
                if rest[2] == "t":
                    c.red_flag = not c.red_flag
                else:
                    c.on_fail = "flag" if c.on_fail == "hard_stop" else "hard_stop"
            elif kind == "ri":
                c.image_url = None
            db.commit()
            txt, kb = edit_menu(c, sid)
            await out.edit_message_text(txt, reply_markup=kb)
        elif kind in ("et", "ei"):
            cid, sid = int(rest[0]), int(rest[1])
            ctx.user_data.update({"await": "edit_text" if kind == "et" else "edit_image", "cond": cid, "sess": sid})
            await out.edit_message_text(f"Current text:\n{db.get(Condition, cid).text}\n\nSend the new text."
                                        if kind == "et" else "Send the image as a photo (not as a file).",
                                        reply_markup=back_to(f"em:{cid}:{sid}"))
        elif kind == "eo":  # edit the two button labels
            cid, sid = int(rest[0]), int(rest[1])
            c = db.get(Condition, cid)
            ctx.user_data.update({"await": "edit_opts", "cond": cid, "sess": sid})
            await out.edit_message_text("Send the two button labels, good answer first, separated by a comma.\n"
                                        f"Example: Clear, Present\nCurrent: {labels(c)[0]}, {labels(c)[1]}",
                                        reply_markup=back_to(f"em:{cid}:{sid}"))
        elif kind == "er":  # the reply messages for this question
            cid, sid = int(rest[0]), int(rest[1])
            ctx.user_data.clear()
            txt, kb = replies_menu(db.get(Condition, cid), sid)
            await out.edit_message_text(txt, reply_markup=kb)
        elif kind == "eg":  # write one reply message
            cid, sid, side = int(rest[0]), int(rest[1]), rest[2]
            c = db.get(Condition, cid)
            ctx.user_data.update({"await": "edit_reply", "cond": cid, "sess": sid, "side": side})
            chosen = labels(c)[0 if side == "g" else 1]
            await out.edit_message_text(f"Send the message to show when you answer \"{chosen}\".\n"
                                        "Send - on its own to remove it.", reply_markup=back_to(f"er:{cid}:{sid}"))
        elif kind == "ad":  # add a question to a stage (before or after another one)
            stage_id, sid = int(rest[0]), int(rest[2])
            ctx.user_data.clear()
            ctx.user_data.update({"await": "add_text", "stage": stage_id, "sess": sid,
                                  "after": None if rest[1] == "e" else int(rest[1])})
            await out.edit_message_text("Send the text of the new question.", reply_markup=back_to(f"bk:{sid}"))
        elif kind == "at":
            if "new_text" not in ctx.user_data:
                await out.edit_message_text("That took too long. Start again with ✏️ Edit → ➕ Add.")
                return
            ctx.user_data["red"] = rest[0] == "r"
            kb = Markup([[Btn("🛑 Hard stop", callback_data="af:h"), Btn("⚠️ Flag", callback_data="af:f")],
                         [Btn("⬅️ Back", callback_data=f"bk:{ctx.user_data['sess']}")]])
            await out.edit_message_text("If it fails?\n🛑 Hard stop: ends the session (close charts)\n"
                                        "⚠️ Flag: noted, you keep going", reply_markup=kb)
        elif kind == "af":
            d = ctx.user_data
            if "new_text" not in d or "red" not in d:
                await out.edit_message_text("That took too long. Start again with ✏️ Edit → ➕ Add.")
                return
            after = d["after"]
            if after is None:  # append at the end of the stage
                top = db.scalar(select(func.max(Condition.position)).where(Condition.stage_id == d["stage"]))
                after = top if top is not None else -1
            for c in db.scalars(select(Condition).where(Condition.stage_id == d["stage"],
                                                        Condition.position > after)):
                c.position += 1
            new = Condition(user_id=OWNER, stage_id=d["stage"], text=d["new_text"], position=after + 1,
                            red_flag=d["red"], on_fail="hard_stop" if rest[0] == "h" else "flag")
            db.add(new)
            sess = db.get(RunSession, d["sess"])
            if sess.status == "passed":  # reopen so the new question gets answered
                sess.status, sess.ended_at = "in_progress", None
            db.commit()
            ctx.user_data.clear()
            txt, kb = edit_menu(new, sess.id)
            await out.edit_message_text("Added. Attach a photo, set replies or change the options here.\n\n" + txt,
                                        reply_markup=kb)
        elif kind == "sc":  # add a whole new section
            stage_id, sid = int(rest[0]), int(rest[1])
            ctx.user_data.clear()
            ctx.user_data.update({"await": "sec_name", "ref_stage": stage_id, "sess": sid})
            await out.edit_message_text("Name the new section (for example: Asset selection).",
                                        reply_markup=back_to(f"bk:{sid}"))
        elif kind == "sp":  # where the new section goes
            d = ctx.user_data
            ref = db.get(Stage, d.get("ref_stage", 0))
            if not ref or "sec_name" not in d:
                await out.edit_message_text("That took too long. Start again with ✏️ Edit → ➕ Add section.")
                return
            pos = ref.position if rest[0] == "b" else ref.position + 1
            for s in db.scalars(select(Stage).where(Stage.user_id == OWNER, Stage.position >= pos)):
                s.position += 1
            new = Stage(user_id=OWNER, checklist_id=ref.checklist_id, name=d["sec_name"], position=pos)
            db.add(new)
            db.commit()
            sid = d["sess"]
            ctx.user_data.clear()
            ctx.user_data.update({"await": "add_text", "stage": new.id, "sess": sid, "after": None})
            await out.edit_message_text(f"Section \"{new.name}\" created. Send the text of its first question.",
                                        reply_markup=back_to(f"bk:{sid}"))
        elif kind == "dq":  # remove a question (asks first)
            cid, sid = int(rest[0]), int(rest[1])
            kb = Markup([[Btn("🗑 Yes, remove", callback_data=f"dY:{cid}:{sid}"),
                          Btn("Cancel", callback_data=f"em:{cid}:{sid}")]])
            await out.edit_message_text(f"Remove this question?\n\n{db.get(Condition, cid).text}", reply_markup=kb)
        elif kind == "dY":
            cid, sid = int(rest[0]), int(rest[1])
            db.get(Condition, cid).on_fail = "hidden"  # hidden, not deleted: old answers keep their history
            db.commit()
            await show_next(out, db, db.get(RunSession, sid))
        elif kind == "bk":  # back from an edit screen
            ctx.user_data.clear()
            sess = db.get(RunSession, int(rest[0]))
            if sess.status == "passed":
                txt, kb = summary(db, sess)
                await out.edit_message_text(txt, reply_markup=kb)
            else:
                await show_next(out, db, sess)
        elif kind == "rc":  # toggle "recheck at end" on a question (capped)
            cid, sid = int(rest[0]), int(rest[1])
            c = db.get(Condition, cid)
            note = ""
            if c.recheck:
                c.recheck = False
            elif len(all_recheck(db)) >= MAX_RECHECK:
                note = f"You already have {MAX_RECHECK} recheck items. Remove one first with /recheck.\n\n"
            else:
                c.recheck = True
            db.commit()
            txt, kb = edit_menu(c, sid)
            await out.edit_message_text(note + txt, reply_markup=kb)
        elif kind == "rk":  # a step of the recheck: show item i, with the voided ones recorded in mask
            await show_recheck(out, db, db.get(RunSession, int(rest[0])), int(rest[1]), int(rest[2]))
        elif kind == "rr":  # remove an item from the recheck list (from /recheck)
            c = db.get(Condition, int(rest[0]))
            if c:
                c.recheck = False
                db.commit()
            txt, kb = recheck_view(db)
            await out.edit_message_text(txt, reply_markup=kb)
        elif kind == "ea":  # edit the message sent after a finished checklist
            ctx.user_data.clear()
            ctx.user_data["await"] = "edit_after"
            await out.edit_message_text("Send the new message. It is sent after you finish a checklist.")
        elif kind == "nd":  # news: which day
            if rest[0] == "other":
                ctx.user_data["await"] = "news_date"
                await out.edit_message_text("Send the date, like 03/12 (day/month).")
            else:
                day = datetime.now(TZ).date() + timedelta(days=1 if rest[0] == "tomorrow" else 0)
                ctx.user_data["await"], ctx.user_data["day"] = "news_time", day.isoformat()
                await out.edit_message_text(f"{day:%a %d %b}: what time is the news? (e.g. 13:30)")
        elif kind == "dp":  # delete a pair
            p = db.get(Instrument, int(rest[0]))
            if p:
                db.delete(p)
                db.commit()
            kb = delpair_markup(db)
            await out.edit_message_text("Removed. Remove another?" if kb else "Removed. No pairs left, use /addpair.",
                                      reply_markup=kb)
        elif kind == "d":  # delete reminder
            r = db.get(Reminder, int(rest[0]))
            if r:
                for j in ctx.application.job_queue.get_jobs_by_name(f"r{r.id}"):
                    j.schedule_removal()
                db.delete(r)
                db.commit()
            txt, kb = reminders_view(db)
            await out.edit_message_text(txt, reply_markup=kb)


# ---------- startup ----------
class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


async def post_init(app: Application):
    with SessionLocal() as db:
        db.execute(delete(Reminder).where(Reminder.kind == "checklist"))  # old dynamic reminders
        db.commit()
        for r in db.scalars(select(Reminder).where(Reminder.user_id == OWNER)):
            schedule(app.job_queue, r)
    schedule_daily(app.job_queue)
    await app.bot.set_my_commands([
        BotCommand("run", "Run a checklist"), BotCommand("news", "Red folder news alert"),
        BotCommand("reminders", "View/delete alerts"),
        BotCommand("addpair", "Add a pair"), BotCommand("delpair", "Remove a pair"),
        BotCommand("recheck", "Questions rechecked before you trade"), BotCommand("aftermessage", "Edit the message after a checklist"), BotCommand("export", "Download your checklist")])


def migrate():
    """Add the new columns to tables that already exist (Postgres). Additive only: nothing is dropped or deleted."""
    if engine.dialect.name != "postgresql":
        return
    first_time = "hidden" not in {c["name"] for c in inspect(engine).get_columns("stages")}
    steps = [
        "ALTER TABLE sessions ADD COLUMN IF NOT EXISTS instrument VARCHAR(50)",
        "ALTER TABLE conditions ADD COLUMN IF NOT EXISTS good_label VARCHAR(30)",
        "ALTER TABLE conditions ADD COLUMN IF NOT EXISTS bad_label VARCHAR(30)",
        "ALTER TABLE stages ADD COLUMN IF NOT EXISTS hidden BOOLEAN DEFAULT FALSE",
        "ALTER TABLE conditions ADD COLUMN IF NOT EXISTS reply_good TEXT",
        "ALTER TABLE conditions ADD COLUMN IF NOT EXISTS reply_bad TEXT",
        "ALTER TABLE conditions ADD COLUMN IF NOT EXISTS recheck BOOLEAN DEFAULT FALSE",
        "ALTER TABLE checklists ADD COLUMN IF NOT EXISTS after_message TEXT",
        "ALTER TABLE answers ALTER COLUMN passed DROP NOT NULL",  # lets Back undo an answer
    ]
    for stmt in steps:
        try:
            with engine.begin() as conn:
                conn.execute(sa_text(stmt))
        except Exception as exc:
            print(f"migration step failed: {stmt} -> {exc}", flush=True)
    try:
        with engine.begin() as conn:
            if first_time:  # runs once, the first start after the column exists: retire the old section, keep its data
                conn.execute(sa_text("UPDATE stages SET hidden = TRUE WHERE user_id = :u AND name = 'Trade management'"),
                             {"u": OWNER})
            conn.execute(sa_text("UPDATE checklists SET after_message = :m WHERE user_id = :u AND after_message IS NULL"),
                         {"m": AFTER_MESSAGE, "u": OWNER})  # fills the default only where nothing is set
    except Exception as exc:
        print(f"migration data step failed: {exc}", flush=True)


async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE):
    """Without this a failed tap is silent: print the traceback and tell the owner something went wrong."""
    import traceback
    traceback.print_exception(type(ctx.error), ctx.error, ctx.error.__traceback__)
    if isinstance(update, Update) and update.effective_user and update.effective_user.id == OWNER \
            and update.effective_chat:
        try:
            await ctx.bot.send_message(update.effective_chat.id, "Something went wrong with that tap. Try again, or send /run.")
        except Exception:
            pass


def main():
    Base.metadata.create_all(engine)
    migrate()
    seed()
    if os.getenv("PORT"):  # lets it run as a Render web service
        threading.Thread(target=lambda: HTTPServer(("", int(os.environ["PORT"])), Health).serve_forever(),
                         daemon=True).start()
    app = Application.builder().token(os.environ["BOT_TOKEN"]).post_init(post_init).build()
    app.add_error_handler(on_error)
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("run", cmd_run))
    app.add_handler(CommandHandler("news", cmd_news))
    app.add_handler(CommandHandler("reminders", cmd_reminders))
    app.add_handler(CommandHandler("addpair", cmd_addpair))
    app.add_handler(CommandHandler("delpair", cmd_delpair))
    app.add_handler(CommandHandler("recheck", cmd_recheck))
    app.add_handler(CommandHandler("aftermessage", cmd_aftermessage))
    app.add_handler(CommandHandler("export", cmd_export))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.run_polling()


if __name__ == "__main__":
    main()