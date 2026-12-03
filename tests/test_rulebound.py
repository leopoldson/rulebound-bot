"""Behaviour tests. They NEVER use the DATABASE_URL from your environment (so they can't touch Neon):
a throwaway SQLite file is used, or TEST_DATABASE_URL if you set it on purpose."""
import asyncio
import json
import os
import sys
import tempfile
import types
from pathlib import Path

os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{tempfile.mkdtemp()}/test.db"
os.environ["OWNER_ID"] = "111"
os.environ["BOT_TOKEN"] = "test"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from sqlalchemy import select
from telegram.ext import JobQueue

import rulebound_bot as rb
from models import Answer, Base, Checklist, Condition, Instrument, RunSession, SessionLocal, Stage, engine

assert "neon" not in str(engine.url).lower(), "refusing to run tests against Neon"


def run(coro):
    return asyncio.run(coro)


def rows(markup):
    return [[(b.text, b.callback_data) for b in row] for row in markup.inline_keyboard] if markup else []


class Chat:
    def __init__(self, log):
        self.log = log

    async def send_message(self, text, reply_markup=None):
        self.log.append(("send", text, rows(reply_markup)))

    async def send_photo(self, photo, caption=None, reply_markup=None):
        self.log.append(("send", caption, rows(reply_markup)))


class Message:
    def __init__(self, log, text=None):
        self.log, self.text, self.photo, self.chat = log, text, [], Chat(log)

    async def delete(self):
        pass

    async def reply_text(self, text, reply_markup=None):
        self.log.append(("send", text, rows(reply_markup)))

    async def reply_document(self, document, filename):
        self.log.append(("doc", filename, document.read()))


class Query:
    def __init__(self, data, log):
        self.data, self.log = data, log
        self.from_user, self.message = types.SimpleNamespace(id=111), Message(log)

    async def answer(self):
        pass

    async def edit_message_text(self, text, reply_markup=None):
        self.log.append(("edit", text, rows(reply_markup)))


class Bot:
    def __init__(self):
        self.log, self.ctx = [], types.SimpleNamespace(user_data={}, application=types.SimpleNamespace(job_queue=None))

    def press(self, data):
        update = types.SimpleNamespace(callback_query=Query(data, self.log), effective_user=types.SimpleNamespace(id=111))
        run(rb.on_button(update, self.ctx))
        return self.text

    def send(self, text):
        update = types.SimpleNamespace(message=Message(self.log, text), effective_user=types.SimpleNamespace(id=111))
        run(rb.on_text(update, self.ctx))
        return self.text

    def command(self, fn):
        update = types.SimpleNamespace(message=Message(self.log), effective_user=types.SimpleNamespace(id=111))
        run(fn(update, self.ctx))
        return self.text

    @property
    def text(self):
        return self.log[-1][1]

    @property
    def kb(self):
        return self.log[-1][2]

    @property
    def flat(self):
        return [b for row in self.kb for b in row]

    def btn(self, part):
        return next(d for t, d in self.flat if part in t)

    def has(self, part):
        return any(part in t for t, _ in self.flat)

    def answer(self, ok=True):
        first = next(d for _, d in self.flat if d.startswith("a:"))
        return self.press(first.rsplit(":", 1)[0] + (":1" if ok else ":0"))

    def start(self, stage="Open"):
        with SessionLocal() as db:
            inst = db.scalar(select(Instrument))
            st = db.scalar(select(Stage).where(Stage.name == stage))
            return self.press(f"s:{inst.id}:{st.id}")


@pytest.fixture
def bot():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    rb.CHAIN.clear()
    with SessionLocal() as db:
        cl = Checklist(user_id=111, name="T", after_message=rb.AFTER_MESSAGE)
        db.add(cl)
        db.flush()
        s1 = Stage(user_id=111, checklist_id=cl.id, name="Open", position=0)
        s2 = Stage(user_id=111, checklist_id=cl.id, name="Entry", position=1)
        db.add_all([s1, s2])
        db.flush()
        for i, (t, red, fail) in enumerate([("q1 first", False, "flag"), ("q2 second", True, "hard_stop"), ("q3 third", False, "flag")]):
            db.add(Condition(user_id=111, stage_id=s1.id, text=t, position=i, red_flag=red, on_fail=fail))
        for i, t in enumerate(["e1 entry one", "e2 entry two"]):
            db.add(Condition(user_id=111, stage_id=s2.id, text=t, position=i, red_flag=False, on_fail="flag"))
        db.add(Instrument(user_id=111, name="NQ", position=0))
        db.commit()
    return Bot()


# ---------- the weekday bug ----------

def test_alerts_run_monday_to_friday_by_the_libraries_own_numbering():
    assert [JobQueue._CRON_MAPPING[d] for d in rb.DAILY_DAYS] == ["mon", "tue", "wed", "thu", "fri"]


# ---------- layout ----------

def test_abandon_is_its_own_full_width_row_without_an_emoji(bot):
    bot.start()
    assert bot.kb[-1] == [("Abandon", bot.kb[-1][0][1])] and bot.kb[-1][0][1].startswith("x:")
    assert len(bot.kb[-1]) == 1


def test_first_question_has_no_back_button_but_the_second_does(bot):
    bot.start()
    assert not bot.has("Back") and bot.has("Edit")
    bot.answer(True)
    assert bot.has("Back")


# ---------- Back ----------

def test_back_lets_you_change_a_mistaken_answer(bot):
    bot.start()
    bot.answer(True)  # q1 met
    assert "q2 second" in bot.text
    bot.press(bot.btn("Back"))
    assert "q1 first" in bot.text and "1/3" in bot.text
    bot.answer(False)  # change q1 to not met
    assert "q2 second" in bot.text
    bot.answer(True)
    bot.answer(True)  # q3 -> stage ends with q1 flagged
    assert "open flag" in bot.text and bot.has("q1 first")


def test_the_changed_answer_is_a_new_row_and_history_is_kept(bot):
    bot.start()
    bot.answer(True)
    bot.press(bot.btn("Back"))
    bot.answer(False)
    with SessionLocal() as db:
        passed = [a.passed for a in db.scalars(select(Answer).order_by(Answer.id))]
    assert passed == [True, None, False]


def test_back_after_a_hard_stop_reopens_the_session(bot):
    bot.start()
    bot.answer(True)
    bot.answer(False)  # q2 is a hard stop
    assert "CLOSE CHARTS" in bot.text and bot.has("Back")
    bot.press(bot.btn("Back"))
    assert "q2 second" in bot.text
    bot.answer(True)
    assert "q3 third" in bot.text
    with SessionLocal() as db:
        assert db.scalar(select(RunSession)).status == "in_progress"


def test_back_crosses_into_the_previous_section(bot):
    bot.start()
    for _ in range(3):
        bot.answer(True)
    assert "Entry" in bot.text and "1/2" in bot.text
    assert bot.has("Back")
    bot.press(bot.btn("Back"))
    assert "q3 third" in bot.text and "Open" in bot.text
    bot.answer(True)
    assert "Entry" in bot.text  # carries on forward again


# ---------- moving between sections ----------

def test_a_clean_section_jumps_straight_to_the_next_one(bot):
    bot.start()
    for _ in range(3):
        bot.answer(True)
    assert "NQ · Entry · 1/2" in bot.text and "e1 entry one" in bot.text
    assert not bot.has("Proceed")


def test_flags_are_shown_and_you_are_asked_before_going_on(bot):
    bot.start()
    bot.answer(True)
    bot.answer(True)
    bot.answer(False)  # q3 flagged
    assert "1 open flag" in bot.text and bot.has("q3 third")
    assert bot.has("Proceed to Entry") and bot.has("Back") and bot.has("Stop here")
    bot.press(bot.btn("Proceed to Entry"))
    assert "e1 entry one" in bot.text


def test_clearing_the_last_flag_offers_to_proceed(bot):
    bot.start()
    bot.answer(True)
    bot.answer(True)
    bot.answer(False)
    bot.press(bot.btn("q3 third"))
    assert "all clear" in bot.text and bot.has("Proceed to Entry")


def test_finishing_the_last_section_sends_the_trade_management_message(bot):
    bot.start()
    for _ in range(5):
        bot.answer(True)
    assert "checklist complete" in bot.text
    assert "Set alerts to remove limits" in bot.text and "Go breakeven when you anticipate a gap fill" in bot.text
    assert "Trail stops correctly to the EQ of the LTF range" in bot.text
    assert bot.has("Run checklist")


def test_the_last_section_with_a_flag_asks_then_finishes(bot):
    bot.start()
    for _ in range(3):
        bot.answer(True)
    bot.answer(True)
    bot.answer(False)
    assert bot.has("Finish checklist")
    bot.press(bot.btn("Finish checklist"))
    assert "checklist complete" in bot.text


def test_trade_management_is_not_a_section(bot):
    with SessionLocal() as db:
        assert "Trade management" not in [s.name for s in db.scalars(select(Stage))]
    bot.press(f"i:{1}")
    assert not bot.has("Trade management")


def test_a_hidden_section_is_not_offered_or_run(bot):
    with SessionLocal() as db:
        db.scalar(select(Stage).where(Stage.name == "Entry")).hidden = True
        db.commit()
    bot.press("i:1")
    assert bot.has("Open") and not bot.has("Entry")
    bot.start()
    for _ in range(3):
        bot.answer(True)
    assert "checklist complete" in bot.text  # nothing visible after Open


# ---------- reply messages ----------

def to_question(bot):
    """Back out of the replies screen and the edit menu (two levels) until a question is showing."""
    for _ in range(3):
        if any(d.startswith("a:") for _, d in bot.flat):
            return
        bot.press(bot.kb[-1][0][1])
    raise AssertionError("never got back to the question")


def set_reply(bot, side, text):
    with SessionLocal() as db:
        c = db.scalar(select(Condition).where(Condition.text == "q1 first"))
        cid = c.id
    bot.press(f"em:{cid}:1")
    bot.press(f"er:{cid}:1")
    bot.press(f"eg:{cid}:1:{side}")
    return bot.send(text)


def test_replies_can_be_set_from_the_edit_menu(bot):
    bot.start()
    out = set_reply(bot, "b", "Expect the SMT to hold. Expect a reversal.")
    assert out.startswith("Saved.") and "Expect the SMT to hold" in out
    out = set_reply(bot, "g", "You can trade continuation.")
    assert "You can trade continuation." in out and "Expect the SMT to hold" in out


def test_answering_with_a_reply_shows_it_then_continues(bot):
    bot.start()
    set_reply(bot, "b", "Expect the SMT to hold. Expect a reversal.")
    to_question(bot)
    bot.answer(False)
    assert "Expect the SMT to hold. Expect a reversal." in bot.text and "Not met" in bot.text
    assert bot.has("Continue")
    bot.press(bot.btn("Continue"))
    assert "q2 second" in bot.text


def test_the_other_answer_with_no_reply_does_not_pause(bot):
    bot.start()
    set_reply(bot, "b", "Only for no.")
    to_question(bot)
    bot.answer(True)
    assert "q2 second" in bot.text


def test_back_from_a_reply_screen_asks_the_question_again(bot):
    bot.start()
    set_reply(bot, "b", "reply text")
    to_question(bot)
    bot.answer(False)
    bot.press(bot.btn("Back"))
    assert "q1 first" in bot.text and not bot.has("Continue")


def test_a_reply_on_a_hard_stop_shows_before_the_stop_screen(bot):
    bot.start()
    bot.answer(True)
    with SessionLocal() as db:
        c = db.scalar(select(Condition).where(Condition.text == "q2 second"))
        c.reply_bad = "Close the charts and walk away."
        db.commit()
    bot.answer(False)
    assert "Close the charts and walk away." in bot.text
    bot.press(bot.btn("Continue"))
    assert "CLOSE CHARTS" in bot.text


def test_a_reply_can_be_removed_with_a_dash(bot):
    bot.start()
    set_reply(bot, "b", "something")
    out = set_reply(bot, "b", "-")
    assert "(none)" in out


# ---------- edit mode ----------

def test_edit_menu_has_add_before_add_after_add_section_and_back(bot):
    bot.start()
    with SessionLocal() as db:
        cid = db.scalar(select(Condition).where(Condition.text == "q2 second")).id
    bot.press(f"em:{cid}:1")
    for part in ("Add before", "Add after", "Add section", "Replies", "Back"):
        assert bot.has(part), part
    assert bot.kb[-1][0][0].endswith("Back")


def test_every_edit_prompt_has_a_back_button(bot):
    bot.start()
    with SessionLocal() as db:
        cid = db.scalar(select(Condition).where(Condition.text == "q1 first")).id
    for data in (f"et:{cid}:1", f"eo:{cid}:1", f"er:{cid}:1", f"eg:{cid}:1:g", "ad:1:0:1", "sc:1:1"):
        bot.press(data)
        assert bot.has("Back"), data


def test_back_from_an_edit_prompt_cancels_it(bot):
    bot.start()
    with SessionLocal() as db:
        cid = db.scalar(select(Condition).where(Condition.text == "q1 first")).id
    bot.press(f"et:{cid}:1")
    bot.press(bot.btn("Back"))
    assert "Editing" in bot.text
    bot.send("this must not overwrite the question")
    with SessionLocal() as db:
        assert db.get(Condition, cid).text == "q1 first"


def add_question(bot, anchor_cb, text, red=False):
    bot.press(anchor_cb)
    bot.send(text)
    bot.press("at:r" if red else "at:c")
    return bot.press("af:f")


def test_add_a_question_before_and_after_keeps_the_order(bot):
    bot.start()
    with SessionLocal() as db:
        c2 = db.scalar(select(Condition).where(Condition.text == "q2 second"))
        sid = db.scalar(select(RunSession)).id
        stage, pos = c2.stage_id, c2.position
    add_question(bot, f"ad:{stage}:{pos - 1}:{sid}", "before q2")
    add_question(bot, f"ad:{stage}:{pos + 1}:{sid}", "after q2")
    with SessionLocal() as db:
        order = [c.text for c in db.scalars(select(Condition).where(Condition.stage_id == stage).order_by(Condition.position))]
    assert order == ["q1 first", "before q2", "q2 second", "after q2", "q3 third"]


def test_add_a_question_before_the_very_first_one(bot):
    bot.start()
    with SessionLocal() as db:
        c1 = db.scalar(select(Condition).where(Condition.text == "q1 first"))
        stage, sid = c1.stage_id, db.scalar(select(RunSession)).id
    add_question(bot, f"ad:{stage}:-1:{sid}", "new first")
    with SessionLocal() as db:
        order = [c.text for c in db.scalars(select(Condition).where(Condition.stage_id == stage).order_by(Condition.position))]
    assert order[0] == "new first" and order[1] == "q1 first"


def test_add_a_whole_new_section_before_and_after(bot):
    bot.start()
    with SessionLocal() as db:
        entry = db.scalar(select(Stage).where(Stage.name == "Entry"))
        sid, stage = db.scalar(select(RunSession)).id, entry.id
    bot.press(f"sc:{stage}:{sid}")
    bot.send("Asset selection")
    assert "Before Entry" in bot.text or bot.has("Before Entry")
    bot.press("sp:b")
    assert "Asset selection" in bot.text and "first question" in bot.text
    bot.send("which asset is leading?")
    bot.press("at:c")
    bot.press("af:f")
    with SessionLocal() as db:
        names = [s.name for s in db.scalars(select(Stage).order_by(Stage.position))]
        new = db.scalar(select(Stage).where(Stage.name == "Asset selection"))
        assert [c.text for c in db.scalars(select(Condition).where(Condition.stage_id == new.id))] == ["which asset is leading?"]
    assert names == ["Open", "Asset selection", "Entry"]
    bot.press(f"sc:{stage}:{sid}")
    bot.send("Wrap up")
    bot.press("sp:a")
    with SessionLocal() as db:
        assert [s.name for s in db.scalars(select(Stage).order_by(Stage.position))] == ["Open", "Asset selection", "Entry", "Wrap up"]


def test_a_new_section_runs_in_order_and_an_empty_one_is_skipped(bot):
    with SessionLocal() as db:
        cl = db.scalar(select(Checklist))
        db.add(Stage(user_id=111, checklist_id=cl.id, name="Empty", position=1))
        for s in db.scalars(select(Stage).where(Stage.name == "Entry")):
            s.position = 2
        db.commit()
    bot.start()
    for _ in range(3):
        bot.answer(True)
    assert "Entry" in bot.text  # skipped "Empty"


# ---------- after message, export ----------

def test_the_after_message_can_be_edited(bot):
    bot.command(rb.cmd_aftermessage)
    assert "Set alerts to remove limits" in bot.text
    bot.press("ea")
    assert "Send the new message" in bot.text
    bot.send("My new trade management note.")
    bot.start()
    for _ in range(5):
        bot.answer(True)
    assert "My new trade management note." in bot.text


def test_export_includes_everything_and_no_image_ids(bot):
    with SessionLocal() as db:
        c = db.scalar(select(Condition).where(Condition.text == "q1 first"))
        c.image_url, c.reply_bad = "AgACsecretFileId", "reply"
        db.scalar(select(Stage).where(Stage.name == "Entry")).hidden = True
        db.commit()
    bot.command(rb.cmd_export)
    kind, filename, raw = bot.log[-1]
    data = json.loads(raw)
    assert kind == "doc" and filename.startswith("rulebound_checklist_") and filename.endswith(".json")
    assert [s["name"] for s in data["stages"]] == ["Open", "Entry"] and data["stages"][1]["hidden"] is True
    assert data["pairs"] == ["NQ"] and "Trade management" in data["after_message"]
    q1 = data["stages"][0]["conditions"][0]
    assert q1["reply_bad"] == "reply" and q1["has_image"] is True
    assert b"AgACsecretFileId" not in raw


# ---------- things that must still work ----------

def test_hard_stop_still_ends_the_session(bot):
    bot.start()
    bot.answer(True)
    bot.answer(False)
    assert "CLOSE CHARTS" in bot.text
    with SessionLocal() as db:
        assert db.scalar(select(RunSession)).status == "failed"


def test_abandon_still_works(bot):
    bot.start()
    bot.press(bot.kb[-1][0][1])
    assert "Abandoned" in bot.text


def test_only_the_owner_can_press_buttons(bot):
    update = types.SimpleNamespace(callback_query=Query("run", bot.log), effective_user=types.SimpleNamespace(id=999))
    update.callback_query.from_user = types.SimpleNamespace(id=999)
    before = len(bot.log)
    run(rb.on_button(update, bot.ctx))
    assert len(bot.log) == before


# ---------- recheck before you trade ----------

def set_recheck(*texts, on=True):
    with SessionLocal() as db:
        for c in db.scalars(select(Condition).where(Condition.text.in_(texts))):
            c.recheck = on
        db.commit()


def run_to_the_end(bot):
    bot.start()
    for _ in range(5):
        bot.answer(True)


def test_recheck_can_be_toggled_from_the_edit_menu(bot):
    bot.start()
    with SessionLocal() as db:
        cid = db.scalar(select(Condition).where(Condition.text == "q1 first")).id
    bot.press(f"em:{cid}:1")
    assert bot.has("Recheck at end: off")
    bot.press(bot.btn("Recheck at end"))
    assert bot.has("Recheck at end: on")
    with SessionLocal() as db:
        assert db.get(Condition, cid).recheck is True
    bot.press(bot.btn("Recheck at end"))
    assert bot.has("Recheck at end: off")


def test_the_recheck_list_is_capped_at_five(bot):
    with SessionLocal() as db:
        stage = db.scalar(select(Stage).where(Stage.name == "Open")).id
        db.add(Condition(user_id=111, stage_id=stage, text="q4 extra", position=9, red_flag=False, on_fail="flag"))
        db.commit()
    set_recheck("q1 first", "q2 second", "q3 third", "e1 entry one", "e2 entry two")
    bot.start()
    with SessionLocal() as db:
        cid = db.scalar(select(Condition).where(Condition.text == "q4 extra")).id
    bot.press(f"em:{cid}:1")
    bot.press(bot.btn("Recheck at end"))
    assert "already have 5 recheck items" in bot.text and bot.has("Recheck at end: off")
    with SessionLocal() as db:
        assert db.get(Condition, cid).recheck is False


def test_after_the_last_section_the_marked_questions_come_back_one_by_one(bot):
    set_recheck("q1 first", "e1 entry one")
    run_to_the_end(bot)
    assert "Recheck before you trade · 1/2" in bot.text and "q1 first" in bot.text
    assert not bot.has("Proceed") and "Set alerts to remove limits" not in bot.text
    bot.press(bot.btn("Met"))
    assert "2/2" in bot.text and "e1 entry one" in bot.text
    bot.press(bot.btn("Met"))
    assert "good to go" in bot.text and "Set alerts to remove limits" in bot.text
    assert bot.has("Recheck now") and bot.has("Run checklist")


def test_a_voided_item_means_not_good_to_go_and_no_trade_management(bot):
    set_recheck("q1 first", "e1 entry one")
    run_to_the_end(bot)
    bot.press(bot.btn("Not met"))  # q1 no longer true
    bot.press(bot.btn("Met"))
    assert "NOT good to go" in bot.text and "q1 first" in bot.text and "e1 entry one" not in bot.text
    assert "Set alerts to remove limits" not in bot.text
    assert bot.has("Recheck again") and bot.has("Back")


def test_recheck_again_starts_over_and_can_come_back_clean(bot):
    set_recheck("q1 first", "e1 entry one")
    run_to_the_end(bot)
    bot.press(bot.btn("Not met"))
    bot.press(bot.btn("Met"))
    bot.press(bot.btn("Recheck again"))
    assert "1/2" in bot.text
    bot.press(bot.btn("Met"))
    bot.press(bot.btn("Met"))
    assert "good to go" in bot.text


def test_recheck_now_is_available_after_a_good_result(bot):
    set_recheck("q1 first")
    run_to_the_end(bot)
    bot.press(bot.btn("Met"))
    assert "good to go" in bot.text
    bot.press(bot.btn("Recheck now"))
    assert "1/1" in bot.text and "q1 first" in bot.text


def test_back_inside_the_recheck(bot):
    set_recheck("q1 first", "e1 entry one")
    run_to_the_end(bot)
    bot.press(bot.btn("Not met"))  # item 1 voided
    assert "2/2" in bot.text
    bot.press(bot.btn("Back"))
    assert "1/2" in bot.text
    bot.press(bot.btn("Met"))  # change my mind: still valid
    bot.press(bot.btn("Met"))
    assert "good to go" in bot.text  # the earlier "voided" was cleared by going back
    bot.press(bot.btn("Recheck now"))
    bot.press(bot.btn("Back"))  # from the first item, back into the last checklist question
    assert "e2 entry two" in bot.text


def test_the_last_voided_item_can_be_changed_from_the_result_screen(bot):
    set_recheck("q1 first", "e1 entry one")
    run_to_the_end(bot)
    bot.press(bot.btn("Met"))
    bot.press(bot.btn("Not met"))  # the last item voided
    assert "NOT good to go" in bot.text
    bot.press(bot.btn("Back"))
    assert "2/2" in bot.text
    bot.press(bot.btn("Met"))
    assert "good to go" in bot.text


def test_red_flag_items_use_their_own_labels(bot):
    set_recheck("q2 second")  # a red flag: Clear / Present
    run_to_the_end(bot)
    assert bot.has("Clear") and bot.has("Present")
    bot.press(bot.btn("Present"))
    assert "NOT good to go" in bot.text and "Present" in bot.text


def test_no_marked_questions_keeps_the_old_ending(bot):
    run_to_the_end(bot)
    assert "checklist complete" in bot.text and "Set alerts to remove limits" in bot.text


def test_items_in_a_hidden_section_or_removed_questions_are_not_asked(bot):
    set_recheck("q1 first", "e1 entry one")
    with SessionLocal() as db:
        db.scalar(select(Stage).where(Stage.name == "Entry")).hidden = True
        db.scalar(select(Condition).where(Condition.text == "q1 first")).on_fail = "hidden"
        db.commit()
    bot.start()
    for _ in range(2):  # q1 is gone, so two questions left in Open
        bot.answer(True)
    assert "checklist complete" in bot.text


def test_only_the_first_five_are_asked_even_if_more_are_marked(bot):
    with SessionLocal() as db:
        stage = db.scalar(select(Stage).where(Stage.name == "Entry")).id
        for i in range(3):
            db.add(Condition(user_id=111, stage_id=stage, text=f"extra {i}", position=10 + i, red_flag=False, on_fail="flag"))
        db.commit()
    set_recheck("q1 first", "q2 second", "q3 third", "e1 entry one", "e2 entry two", "extra 0", "extra 1", "extra 2")
    bot.start()
    for _ in range(8):
        bot.answer(True)
    assert "Recheck before you trade · 1/5" in bot.text


def test_a_stale_recheck_button_does_not_crash(bot):
    set_recheck("q1 first")
    run_to_the_end(bot)
    bot.press("rk:1:9:0")  # an index past the end
    assert "good to go" in bot.text


def test_the_recheck_command_lists_and_removes(bot):
    out = bot.command(rb.cmd_recheck)
    assert "No recheck items yet" in out
    set_recheck("q1 first", "e1 entry one")
    out = bot.command(rb.cmd_recheck)
    assert "(2/5)" in out and "1. q1 first" in out and "2. e1 entry one" in out
    bot.press(bot.btn("q1 first"))
    assert "(1/5)" in bot.text and "q1 first" not in bot.text.split("\n\n")[1]


def test_export_includes_the_recheck_flag(bot):
    set_recheck("q1 first")
    bot.command(rb.cmd_export)
    data = json.loads(bot.log[-1][2])
    flags = {c["text"]: c["recheck"] for s in data["stages"] for c in s["conditions"]}
    assert flags["q1 first"] is True and flags["q2 second"] is False
