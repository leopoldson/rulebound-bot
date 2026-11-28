import os
import re
import threading
from datetime import datetime, time as dtime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select
from sqlalchemy import text as sa_text
from telegram import BotCommand
from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup as Markup
from telegram import Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

from models import (Answer, Base, Checklist, Condition, Instrument, Reminder, RunSession,
                    SessionLocal, Stage, engine, now)
from seed_data import CHECKLIST_NAME, DEFAULT_PAIRS, STAGES

OWNER = int(os.environ["OWNER_ID"])
TZ = ZoneInfo(os.getenv("TZ_NAME", "Africa/Lagos"))
LEAD_MIN = 30  # heads-up before red folder news

# Fixed daily alerts (Mon-Fri), times in TZ_NAME. EDIT THESE.
DAILY_ALERTS = [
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
    "/run – run a checklist\n"
    "/news – red folder news alert\n"
    "/reminders – view/delete alerts\n\n"
    "Pairs: /addpair · /delpair\n"
    f"Times: {TZ.key}"
)


def is_owner(update: Update) -> bool:
    return update.effective_user.id == OWNER


def aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------- seeding ----------
def seed():
    with SessionLocal() as db:
        if not db.scalar(select(Checklist).where(Checklist.user_id == OWNER)):
            cl = Checklist(user_id=OWNER, name=CHECKLIST_NAME)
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
def conds(db, stage_id):
    return db.scalars(select(Condition).where(Condition.stage_id == stage_id, Condition.on_fail != "hidden")
                      .order_by(Condition.position)).all()


def latest(db, session_id):
    rows = db.scalars(select(Answer).where(Answer.session_id == session_id).order_by(Answer.id)).all()
    return {a.condition_id: a.passed for a in rows}  # newest row per condition wins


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
            await msg.chat.send_photo(photo=image, caption=txt, reply_markup=reply_markup)
        else:
            await msg.chat.send_message(txt, reply_markup=reply_markup)
        if self.edit:
            try:
                await msg.delete()
            except Exception:
                pass


def edit_menu(c, sid):
    kind = "🚩 red flag" if c.red_flag else "✅ condition"
    fail = "🛑 hard stop" if c.on_fail == "hard_stop" else "⚠️ flag"
    rows = [[Btn("✏️ Text", callback_data=f"et:{c.id}:{sid}"), Btn("🖼 Image", callback_data=f"ei:{c.id}:{sid}")],
            [Btn("✏️ Option labels", callback_data=f"eo:{c.id}:{sid}")],
            [Btn(f"Type: {kind}", callback_data=f"tg:{c.id}:{sid}:t")],
            [Btn(f"On fail: {fail}", callback_data=f"tg:{c.id}:{sid}:s")],
            [Btn("➕ Add after this", callback_data=f"ad:{c.stage_id}:{c.position}:{sid}"),
             Btn("🗑 Remove", callback_data=f"dq:{c.id}:{sid}")]]
    if c.image_url:
        rows.append([Btn("🗑 Remove image", callback_data=f"ri:{c.id}:{sid}")])
    rows.append([Btn("⬅️ Back", callback_data=f"bk:{sid}")])
    return f"Editing:\n\n{c.text}", Markup(rows)


def question(cond, sess, stage_name, n, total):
    good = cond.good_label or ("Clear" if cond.red_flag else "Met")
    bad = cond.bad_label or ("Present" if cond.red_flag else "Not met")
    ok_txt, bad_txt = "✅ " + good, ("🚩 " if cond.red_flag else "❌ ") + bad
    stop = "🛑 " if cond.on_fail == "hard_stop" else ""
    kb = Markup([
        [Btn(ok_txt, callback_data=f"a:{sess.id}:{cond.id}:1"), Btn(bad_txt, callback_data=f"a:{sess.id}:{cond.id}:0")],
        [Btn("✏️ Edit", callback_data=f"em:{cond.id}:{sess.id}"), Btn("⏹ Abandon", callback_data=f"x:{sess.id}")],
    ])
    return f"{sess.instrument} · {stage_name} · {n}/{total}\n\n{stop}{cond.text}", kb


def summary(db, sess):
    stage = db.get(Stage, sess.stage_id)
    label = f"{sess.instrument} · {stage.name}"
    if sess.status == "failed":
        last = db.scalars(select(Answer).where(Answer.session_id == sess.id, Answer.passed.is_(False))
                          .order_by(Answer.id.desc())).first()
        return f"🛑 {label}: CLOSE CHARTS.\n\nStopped on:\n{db.get(Condition, last.condition_id).text}", None
    ans = latest(db, sess.id)
    flags = [c for c in conds(db, sess.stage_id) if ans.get(c.id) is False]
    add = [Btn("➕ Add question to this stage", callback_data=f"ad:{sess.stage_id}:e:{sess.id}")]
    if not flags:
        return f"✅ {label}: all clear.", Markup([add])
    rows = [[Btn("✅ " + short(c.text), callback_data=f"f:{sess.id}:{c.id}")] for c in flags] + [add]
    return f"⚠️ {label}: {len(flags)} open flag(s).\nTap one when it clears.", Markup(rows)


async def show_next(out, db, sess):
    cs = conds(db, sess.stage_id)
    done = set(latest(db, sess.id))  # resume = first condition with no answer yet
    nxt = next((c for c in cs if c.id not in done), None)
    image = None
    if nxt is None:
        sess.status, sess.ended_at = "passed", now()
        db.commit()
        txt, kb = summary(db, sess)
    else:
        txt, kb = question(nxt, sess, db.get(Stage, sess.stage_id).name, cs.index(nxt) + 1, len(cs))
        image = nxt.image_url
    await out.edit_message_text(txt, reply_markup=kb, image=image)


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


def schedule_daily(jq):
    for hhmm, msg in DAILY_ALERTS:
        h, mi = map(int, hhmm.split(":"))
        jq.run_daily(fire_daily, time=dtime(h, mi, tzinfo=TZ), days=(0, 1, 2, 3, 4),
                     name=f"daily{hhmm}", data=msg)


async def fire_daily(ctx: ContextTypes.DEFAULT_TYPE):
    kb = Markup([[Btn("▶️ Run checklist", callback_data="run")]])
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
        kb = Markup([[Btn("✅ Condition", callback_data="at:c"), Btn("🚩 Red flag", callback_data="at:r")]])
        await update.message.reply_text("What kind is it?\n✅ Condition: you answer Met / Not met\n"
                                        "🚩 Red flag: you answer Clear / Present", reply_markup=kb)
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


# ---------- buttons ----------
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
            stages = db.scalars(select(Stage).where(Stage.user_id == OWNER).order_by(Stage.position)).all()
            kb = Markup([[Btn(("> " if s.id in open_stages else "") + s.name,
                              callback_data=f"s:{inst.id}:{s.id}")] for s in stages])
            await out.edit_message_text(f"{inst.name} Checklist: What would you like to evaluate?", reply_markup=kb)
        elif kind == "run":  # from a daily alert
            await out.edit_message_text("What are you trading?" + PAD, reply_markup=pairs_markup(db))
        elif kind == "s":  # start or resume (pair, stage)
            inst, stage_id = db.get(Instrument, int(rest[0])), int(rest[1])
            if not inst:
                await out.edit_message_text("That pair no longer exists. /run")
                return
            sess = db.scalar(select(RunSession).where(
                RunSession.user_id == OWNER, RunSession.stage_id == stage_id,
                RunSession.instrument == inst.name, RunSession.status == "in_progress"))
            if not sess:
                sess = RunSession(user_id=OWNER, stage_id=stage_id, instrument=inst.name)
                db.add(sess)
                db.commit()
            await show_next(out, db, sess)
        elif kind == "a":  # answer a condition
            sid, cid, ok = int(rest[0]), int(rest[1]), rest[2] == "1"
            sess = db.get(RunSession, sid)
            if sess.status != "in_progress":
                await out.edit_message_text("That session already ended. /run to start another.")
                return
            cond = db.get(Condition, cid)
            db.add(Answer(user_id=OWNER, session_id=sid, condition_id=cid, passed=ok))
            db.commit()
            if not ok and cond.on_fail == "hard_stop":
                sess.status, sess.ended_at = "failed", now()
                db.commit()
                txt, kb = summary(db, sess)
                await out.edit_message_text(txt, reply_markup=kb)
            else:
                await show_next(out, db, sess)
        elif kind == "x":  # abandon
            sess = db.get(RunSession, int(rest[0]))
            if sess.status == "in_progress":
                sess.status, sess.ended_at = "abandoned", now()
                db.commit()
            await out.edit_message_text("⏹ Abandoned. /run to start again.")
        elif kind == "f":  # flag cleared later: new answer row, old one stays
            sid, cid = int(rest[0]), int(rest[1])
            db.add(Answer(user_id=OWNER, session_id=sid, condition_id=cid, passed=True))
            db.commit()
            txt, kb = summary(db, db.get(RunSession, sid))
            await out.edit_message_text(txt, reply_markup=kb)
        elif kind in ("em", "tg", "ri"):  # edit menu
            cid, sid = int(rest[0]), int(rest[1])
            c = db.get(Condition, cid)
            if kind == "tg":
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
                                        if kind == "et" else "Send the image as a photo (not as a file).")
        elif kind == "eo":  # edit the two button labels
            cid, sid = int(rest[0]), int(rest[1])
            c = db.get(Condition, cid)
            ctx.user_data.update({"await": "edit_opts", "cond": cid, "sess": sid})
            cur = (f"{c.good_label or ('Clear' if c.red_flag else 'Met')}, "
                   f"{c.bad_label or ('Present' if c.red_flag else 'Not met')}")
            await out.edit_message_text("Send the two button labels, good answer first, separated by a comma.\n"
                                        f"Example: Clear, Present\nCurrent: {cur}")
        elif kind == "ad":  # add a question to a stage
            stage_id, sid = int(rest[0]), int(rest[2])
            ctx.user_data.clear()
            ctx.user_data.update({"await": "add_text", "stage": stage_id, "sess": sid,
                                  "after": None if rest[1] == "e" else int(rest[1])})
            await out.edit_message_text("Send the text of the new question.")
        elif kind == "at":
            if "new_text" not in ctx.user_data:
                await out.edit_message_text("That took too long. Start again with ✏️ Edit → ➕ Add after this.")
                return
            ctx.user_data["red"] = rest[0] == "r"
            kb = Markup([[Btn("🛑 Hard stop", callback_data="af:h"), Btn("⚠️ Flag", callback_data="af:f")]])
            await out.edit_message_text("If it fails?\n🛑 Hard stop: ends the session (close charts)\n"
                                        "⚠️ Flag: noted, you keep going", reply_markup=kb)
        elif kind == "af":
            d = ctx.user_data
            if "new_text" not in d or "red" not in d:
                await out.edit_message_text("That took too long. Start again with ✏️ Edit → ➕ Add after this.")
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
            await out.edit_message_text("Added. Attach a photo or change the options here.\n\n" + txt,
                                        reply_markup=kb)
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
        elif kind == "bk":  # back to the question
            ctx.user_data.clear()
            await show_next(out, db, db.get(RunSession, int(rest[0])))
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
        BotCommand("addpair", "Add a pair"), BotCommand("delpair", "Remove a pair")])


def main():
    Base.metadata.create_all(engine)
    for stmt in ("ALTER TABLE sessions ADD COLUMN IF NOT EXISTS instrument VARCHAR(50)",
                 "ALTER TABLE conditions ADD COLUMN IF NOT EXISTS good_label VARCHAR(30)",
                 "ALTER TABLE conditions ADD COLUMN IF NOT EXISTS bad_label VARCHAR(30)"):
        try:  # add new columns to tables that already exist (Postgres)
            with engine.begin() as conn:
                conn.execute(sa_text(stmt))
        except Exception:
            pass
    seed()
    if os.getenv("PORT"):  # lets it run as a Render web service
        threading.Thread(target=lambda: HTTPServer(("", int(os.environ["PORT"])), Health).serve_forever(),
                         daemon=True).start()
    app = Application.builder().token(os.environ["BOT_TOKEN"]).post_init(post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("run", cmd_run))
    app.add_handler(CommandHandler("news", cmd_news))
    app.add_handler(CommandHandler("reminders", cmd_reminders))
    app.add_handler(CommandHandler("addpair", cmd_addpair))
    app.add_handler(CommandHandler("delpair", cmd_delpair))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.run_polling()


if __name__ == "__main__":
    main()