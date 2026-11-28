import os
import re
import threading
from datetime import datetime, time as dtime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy import text as sa_text
from telegram import BotCommand
from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup as Markup
from telegram import Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

from models import (Answer, Base, Checklist, Condition, Instrument, Reminder, RunSession,
                    SessionLocal, Stage, engine, now)
from seed_data import CHECKLIST_NAME, DEFAULT_PAIRS, STAGES

OWNER = int(os.environ["OWNER_ID"])
TZ = ZoneInfo(os.getenv("TZ_NAME", "Africa/Lagos"))
LEAD_MIN = 30  # heads-up before red folder news

HELP = (
    "/run – run a checklist (pick pair, then stage; unfinished stages resume)\n"
    "/remind 06:30 – daily reminder to run a stage (Mon–Fri; add 'daily' for weekends)\n"
    "/news 13:30 [tomorrow|YYYY-MM-DD] [note] – red folder news alert\n"
    "/reminders – view or delete reminders\n"
    "/addpair NAME · /delpair NAME – manage your pairs\n\n"
    f"Times are {TZ.key} time."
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
    return db.scalars(select(Condition).where(Condition.stage_id == stage_id)
                      .order_by(Condition.position)).all()


def latest(db, session_id):
    rows = db.scalars(select(Answer).where(Answer.session_id == session_id).order_by(Answer.id)).all()
    return {a.condition_id: a.passed for a in rows}  # newest row per condition wins


def short(txt):
    return txt.split("→")[0].strip()[:45]


def question(cond, sess, stage_name, total):
    ok, bad = ("✅ Clear", "🚩 Present") if cond.red_flag else ("✅ Met", "❌ Not met")
    stop = "🛑 " if cond.on_fail == "hard_stop" else ""
    kb = Markup([
        [Btn(ok, callback_data=f"a:{sess.id}:{cond.id}:1"), Btn(bad, callback_data=f"a:{sess.id}:{cond.id}:0")],
        [Btn("⏹ Abandon", callback_data=f"x:{sess.id}")],
    ])
    return f"{sess.instrument} · {stage_name} · {cond.position + 1}/{total}\n\n{stop}{cond.text}", kb


def summary(db, sess):
    stage = db.get(Stage, sess.stage_id)
    label = f"{sess.instrument} · {stage.name}"
    if sess.status == "failed":
        last = db.scalars(select(Answer).where(Answer.session_id == sess.id, Answer.passed.is_(False))
                          .order_by(Answer.id.desc())).first()
        return f"🛑 {label}: CLOSE CHARTS.\n\nStopped on:\n{db.get(Condition, last.condition_id).text}", None
    ans = latest(db, sess.id)
    flags = [c for c in conds(db, sess.stage_id) if ans.get(c.id) is False]
    if not flags:
        return f"✅ {label}: all clear.", None
    rows = [[Btn("✅ " + short(c.text), callback_data=f"f:{sess.id}:{c.id}")] for c in flags]
    return f"⚠️ {label}: {len(flags)} open flag(s).\nTap one when it clears.", Markup(rows)


async def show_next(q, db, sess):
    cs = conds(db, sess.stage_id)
    done = set(latest(db, sess.id))  # resume = first condition with no answer yet
    nxt = next((c for c in cs if c.id not in done), None)
    if nxt is None:
        sess.status, sess.ended_at = "passed", now()
        db.commit()
        txt, kb = summary(db, sess)
    else:
        txt, kb = question(nxt, sess, db.get(Stage, sess.stage_id).name, len(cs))
    await q.edit_message_text(txt, reply_markup=kb)


def pair_buttons(db, stage_id):
    pairs = db.scalars(select(Instrument).where(Instrument.user_id == OWNER).order_by(Instrument.position)).all()
    return Markup([[Btn(p.name, callback_data=f"s:{p.id}:{stage_id}")] for p in pairs])


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if is_owner(update):
        await update.message.reply_text(HELP)


async def cmd_run(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    with SessionLocal() as db:
        pairs = db.scalars(select(Instrument).where(Instrument.user_id == OWNER)
                           .order_by(Instrument.position)).all()
    kb = Markup([[Btn(p.name, callback_data=f"i:{p.id}")] for p in pairs])
    await update.message.reply_text("What are you trading?", reply_markup=kb)


# ---------- pairs ----------
async def cmd_addpair(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    name = " ".join(ctx.args).strip()
    if not is_owner(update) or not name:
        return
    with SessionLocal() as db:
        n = len(db.scalars(select(Instrument).where(Instrument.user_id == OWNER)).all())
        db.add(Instrument(user_id=OWNER, name=name[:50], position=n))
        db.commit()
    await update.message.reply_text(f"Added {name}.")


async def cmd_delpair(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    name = " ".join(ctx.args).strip()
    if not is_owner(update) or not name:
        return
    with SessionLocal() as db:
        p = db.scalar(select(Instrument).where(Instrument.user_id == OWNER, Instrument.name.ilike(name)))
        if p:
            db.delete(p)
            db.commit()
    await update.message.reply_text(f"Removed {name}." if p else f"No pair called {name}.")


# ---------- reminders ----------
def parse_hm(s):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s or "")
    if not m:
        return None
    h, mi = int(m[1]), int(m[2])
    return (h, mi) if h < 24 and mi < 60 else None


def schedule(jq, r):
    if r.kind == "checklist":
        h, mi = map(int, r.time_of_day.split(":"))
        jq.run_daily(fire_checklist, time=dtime(h, mi, tzinfo=TZ),
                     days=tuple(int(d) for d in r.days.split(",")), name=f"r{r.id}", data=r.id)
    else:
        event = aware(r.event_at)
        heads_up = event - timedelta(minutes=r.lead_minutes)
        if heads_up > datetime.now(timezone.utc):
            jq.run_once(fire_news, when=heads_up, name=f"r{r.id}", data=(r.id, "soon"))
        if event > datetime.now(timezone.utc):
            jq.run_once(fire_news, when=event, name=f"r{r.id}", data=(r.id, "now"))


async def fire_checklist(ctx: ContextTypes.DEFAULT_TYPE):
    with SessionLocal() as db:
        r = db.get(Reminder, ctx.job.data)
        stage = db.get(Stage, r.stage_id) if r else None
    if stage:
        kb = Markup([[Btn("▶️ Start", callback_data=f"p:{stage.id}")]])
        await ctx.bot.send_message(OWNER, f"⏰ Time to run: {stage.name}", reply_markup=kb)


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


async def cmd_remind(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    hm = parse_hm(ctx.args[0] if ctx.args else None)
    if not hm:
        await update.message.reply_text("Usage: /remind 06:30  (add 'daily' to include weekends)")
        return
    span = "d" if "daily" in [a.lower() for a in ctx.args[1:]] else "w"
    with SessionLocal() as db:
        stages = db.scalars(select(Stage).where(Stage.user_id == OWNER).order_by(Stage.position)).all()
    code = f"{hm[0]:02d}{hm[1]:02d}"
    kb = Markup([[Btn(s.name, callback_data=f"rm:{code}:{span}:{s.id}")] for s in stages])
    await update.message.reply_text(f"Which stage should I remind you to run at {code[:2]}:{code[2:]}?",
                                    reply_markup=kb)


async def cmd_news(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    hm = parse_hm(ctx.args[0] if ctx.args else None)
    if not hm:
        await update.message.reply_text("Usage: /news 13:30 [tomorrow|YYYY-MM-DD] [note]")
        return
    rest, day = ctx.args[1:], datetime.now(TZ).date()
    try:
        if rest and rest[0].lower() == "tomorrow":
            day, rest = day + timedelta(days=1), rest[1:]
        elif rest and re.fullmatch(r"\d{4}-\d{2}-\d{2}", rest[0]):
            day, rest = datetime.strptime(rest[0], "%Y-%m-%d").date(), rest[1:]
    except ValueError:
        await update.message.reply_text("That date doesn't look right. Use YYYY-MM-DD.")
        return
    event = datetime.combine(day, dtime(*hm), tzinfo=TZ)
    if event <= datetime.now(TZ):
        await update.message.reply_text("That time has already passed. Add 'tomorrow' or a date, "
                                        "e.g. /news 13:30 tomorrow")
        return
    with SessionLocal() as db:
        r = Reminder(user_id=OWNER, kind="news", event_at=event.astimezone(timezone.utc),
                     lead_minutes=LEAD_MIN, note=" ".join(rest) or None)
        db.add(r)
        db.commit()
        schedule(ctx.application.job_queue, r)
    await update.message.reply_text(
        f"🚨 Set for {event:%a %d %b %H:%M}. I'll warn you {LEAD_MIN} min before and at the time.")


def reminders_view(db):
    rows = []
    for r in db.scalars(select(Reminder).where(Reminder.user_id == OWNER).order_by(Reminder.id)):
        if r.kind == "checklist":
            label = (f"{db.get(Stage, r.stage_id).name} {r.time_of_day} "
                     + ("daily" if r.days.count(",") == 6 else "Mon–Fri"))
        else:
            when = aware(r.event_at).astimezone(TZ)
            if when < datetime.now(TZ):
                continue
            label = f"News {when:%a %d %b %H:%M}"
        rows.append([Btn("🗑 " + label, callback_data=f"d:{r.id}")])
    if not rows:
        return "No reminders yet. Try /remind 06:30 or /news 13:30", None
    return "Your reminders (tap to delete):", Markup(rows)


async def cmd_reminders(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return
    with SessionLocal() as db:
        txt, kb = reminders_view(db)
    await update.message.reply_text(txt, reply_markup=kb)


# ---------- buttons ----------
async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if q.from_user.id != OWNER:
        return
    kind, *rest = q.data.split(":")
    with SessionLocal() as db:
        if kind == "i":  # pair chosen -> pick stage
            inst = db.get(Instrument, int(rest[0]))
            if not inst:
                await q.edit_message_text("That pair no longer exists. /run")
                return
            open_stages = {s.stage_id for s in db.scalars(select(RunSession).where(
                RunSession.user_id == OWNER, RunSession.status == "in_progress",
                RunSession.instrument == inst.name))}
            stages = db.scalars(select(Stage).where(Stage.user_id == OWNER).order_by(Stage.position)).all()
            kb = Markup([[Btn(("▶ " if s.id in open_stages else "") + s.name,
                              callback_data=f"s:{inst.id}:{s.id}")] for s in stages])
            await q.edit_message_text(f"{inst.name}: which stage? (▶ = unfinished)", reply_markup=kb)
        elif kind == "p":  # from an alert: stage known, pick pair
            await q.edit_message_text("What are you trading?", reply_markup=pair_buttons(db, int(rest[0])))
        elif kind == "s":  # start or resume (pair, stage)
            inst, stage_id = db.get(Instrument, int(rest[0])), int(rest[1])
            if not inst:
                await q.edit_message_text("That pair no longer exists. /run")
                return
            sess = db.scalar(select(RunSession).where(
                RunSession.user_id == OWNER, RunSession.stage_id == stage_id,
                RunSession.instrument == inst.name, RunSession.status == "in_progress"))
            if not sess:
                sess = RunSession(user_id=OWNER, stage_id=stage_id, instrument=inst.name)
                db.add(sess)
                db.commit()
            await show_next(q, db, sess)
        elif kind == "a":  # answer a condition
            sid, cid, ok = int(rest[0]), int(rest[1]), rest[2] == "1"
            sess = db.get(RunSession, sid)
            if sess.status != "in_progress":
                await q.edit_message_text("That session already ended. /run to start another.")
                return
            cond = db.get(Condition, cid)
            db.add(Answer(user_id=OWNER, session_id=sid, condition_id=cid, passed=ok))
            db.commit()
            if not ok and cond.on_fail == "hard_stop":
                sess.status, sess.ended_at = "failed", now()
                db.commit()
                txt, kb = summary(db, sess)
                await q.edit_message_text(txt, reply_markup=kb)
            else:
                await show_next(q, db, sess)
        elif kind == "x":  # abandon
            sess = db.get(RunSession, int(rest[0]))
            if sess.status == "in_progress":
                sess.status, sess.ended_at = "abandoned", now()
                db.commit()
            await q.edit_message_text("⏹ Abandoned. /run to start again.")
        elif kind == "f":  # flag cleared later: new answer row, old one stays
            sid, cid = int(rest[0]), int(rest[1])
            db.add(Answer(user_id=OWNER, session_id=sid, condition_id=cid, passed=True))
            db.commit()
            txt, kb = summary(db, db.get(RunSession, sid))
            await q.edit_message_text(txt, reply_markup=kb)
        elif kind == "rm":  # reminder stage chosen
            hhmm, span, stage_id = rest[0], rest[1], int(rest[2])
            r = Reminder(user_id=OWNER, kind="checklist", stage_id=stage_id,
                         time_of_day=f"{hhmm[:2]}:{hhmm[2:]}",
                         days="0,1,2,3,4,5,6" if span == "d" else "0,1,2,3,4")
            db.add(r)
            db.commit()
            schedule(ctx.application.job_queue, r)
            await q.edit_message_text(f"⏰ Set: {db.get(Stage, stage_id).name} at {r.time_of_day} "
                                      f"({'every day' if span == 'd' else 'Mon–Fri'}).")
        elif kind == "d":  # delete reminder
            r = db.get(Reminder, int(rest[0]))
            if r:
                for j in ctx.application.job_queue.get_jobs_by_name(f"r{r.id}"):
                    j.schedule_removal()
                db.delete(r)
                db.commit()
            txt, kb = reminders_view(db)
            await q.edit_message_text(txt, reply_markup=kb)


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
        for r in db.scalars(select(Reminder).where(Reminder.user_id == OWNER)):
            schedule(app.job_queue, r)
    await app.bot.set_my_commands([
        BotCommand("run", "Run a checklist"), BotCommand("remind", "Daily checklist reminder"),
        BotCommand("news", "Red folder news alert"), BotCommand("reminders", "View/delete reminders"),
        BotCommand("addpair", "Add a pair"), BotCommand("delpair", "Remove a pair")])


def main():
    Base.metadata.create_all(engine)
    try:  # add the new column if the table already existed (Postgres)
        with engine.begin() as conn:
            conn.execute(sa_text("ALTER TABLE sessions ADD COLUMN IF NOT EXISTS instrument VARCHAR(50)"))
    except Exception:
        pass
    seed()
    if os.getenv("PORT"):  # lets it run as a Render web service
        threading.Thread(target=lambda: HTTPServer(("", int(os.environ["PORT"])), Health).serve_forever(),
                         daemon=True).start()
    app = Application.builder().token(os.environ["BOT_TOKEN"]).post_init(post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("run", cmd_run))
    app.add_handler(CommandHandler("remind", cmd_remind))
    app.add_handler(CommandHandler("news", cmd_news))
    app.add_handler(CommandHandler("reminders", cmd_reminders))
    app.add_handler(CommandHandler("addpair", cmd_addpair))
    app.add_handler(CommandHandler("delpair", cmd_delpair))
    app.add_handler(CallbackQueryHandler(on_button))
    app.run_polling()


if __name__ == "__main__":
    main()
