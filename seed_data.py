# (text, kind, severity)
# kind: "R" = red flag (buttons: Present / Clear), "C" = condition (buttons: Met / Not met)
# severity: "H" = hard stop (ends the session, close charts), "F" = flag (recorded, session continues)
CHECKLIST_NAME = "Main checklist"

STAGES = [
    ("Daily open", [
        ("economic calendar: bank holidays → low probability, skip day", "R", "H"),
        ("economic calendar: set alarms for red folder news", "C", "F"),
        ("mark out NDOG", "C", "F"),
        ("check for SMT/PSP/SS anytime we take a daily relevant swing and all timeframes", "C", "F"),
        ("3 daily expansion candles → low probability, anticipate new phase of price", "R", "F"),
        ("daily candle has to trade far to form the wick (forms a big wick) → low probability, skip day", "R", "H"),
        ("fomc day → don't trade before", "R", "F"),
    ]),
    ("Intraday: time", [
        ("asia session → close charts", "R", "H"),
        ("trade forms outside of 2AM:5AM, 9.30AM:12PM → close charts", "R", "H"),
        ("trading 5-8AM candles before 9.30 without daily and h4 asset sync, without pre-driver manipulation → low probability, skip", "R", "F"),
        ("fomc day → don't trade before the news release", "R", "F"),
    ]),
    ("Intraday: price", [
        ("economic calendar: don't trade on the funded around red folder news", "R", "H"),
        ("driver pairing: trading before the manipulation/driver → low probability", "R", "F"),
        ("day after big expansion → low probability (especially for intraday swings) → wait for the upper wick of the daily candle to form, then target the bearish move back to the daily open/PDH or PDL, because price is not guaranteed to expand to further draws", "R", "F"),
        ("bearish monday/daily candle opening up as open-low from 18:00 HOTD", "R", "F"),
        ("obvious h1 consolidation profile at the reversal → low probability → wait for continuation", "R", "F"),
        ("trading daily candle that opens as open-low (no protraction phase): wait for h4 gap fill → trade continuation from h4 gap", "R", "F"),
        ("asia + london expanded without close draws to target in NY → low probability NY session", "R", "F"),
        ("triad is decoupled → low probability till we get asset sync (advanced premium discount)", "R", "F"),
        ("price fails to manipulate relevant swing but closes below it → low probability for continuation → potential reversal till we re-manipulate and v-shape away", "R", "F"),
        ("close proximity smt? → confirm the reversal with a strength switch", "C", "F"),
        ("deep retracement without reaction from a relevant swing that makes it retrace → low probability for expansion", "R", "F"),
    ]),
    ("Profiling", [
        ("daily candle opening wrongly (open-low in a bearish day) → low probability", "R", "F"),
        ("cx candle not respecting eq of the previous candles → big wick → low probability", "R", "F"),
        ("h4/h1 candle opening with deep protraction → does not support expansion → skip the whole candle", "R", "H"),
    ]),
    ("DOL", [
        ("DOL is not previous session high/low, daily high/low, daily open, equal/close proximity highs and lows → low probability", "R", "F"),
        ("DOL is far away → low probability", "R", "F"),
    ]),
    ("Asset sync", [
        ("true reversal: not in close proximity → smt will hold → low probability to look for continuation", "R", "F"),
        ("not supported by a 2-stage at the point of reversal → low probability to look for continuation", "R", "F"),
    ]),
    ("The model", [
        ("new opposing expansion leading to consolidation/retracement coming from original expansion phase on asset to trade or correlated asset → low probability to trade against the new pop", "R", "F"),
        ("mark out key levels (relevant swings and FVGs)", "C", "F"),
        ("gap filtering (after relevant swing is tapped → don't use m15 gaps anymore)", "C", "F"),
        ("close proximity failure swings without SMT when anticipating reversal → low probability", "R", "F"),
        ("close proximity failure swings on asset 1 when framing reversal on asset 2 → low probability till it is taken out", "R", "F"),
        ("trading into high resistance or framing trades from high resistance → low probability", "R", "F"),
        ("c2 wick too big → does not support expansion → low probability", "R", "F"),
    ]),
    ("Confirming swings", [
        ("check for SMT/PSP/SS anytime we take a daily/h4/h1/m30 relevant swing", "C", "F"),
        ("using 1 timeframe's CIC to confirm a different timeframe's key level → low probability", "R", "F"),
        ("psp inside gap has to be on consecutive candles or we create a relevant swing and sweep that with smt or psp", "C", "F"),
        ("only use m15 for SS not SMT, only use m30/h1 for SMT", "C", "F"),
    ]),
    ("Entry", [
        ("trading at HOTD/LOTD without close draws → low probability", "R", "F"),
        ("trading the middle asset in decoupling → low probability", "R", "F"),
        ("no v-shape reversal → low probability", "R", "F"),
        ("price is forming a gap on the h1/m30/m15/m5 → wait for gap fill, don't place your stop above the gap", "R", "F"),
        ("second OB should have tapped into the first CISD's expansion phase's eq", "C", "F"),
        ("OB for CSD is a consolidation candle (big wick, small body) → low probability", "R", "F"),
        ("m5 choppy → drop to m3 → m3 choppy → close charts", "R", "H"),
        ("CISD formed slowly by many candles → low probability", "R", "F"),
        ("trading reversals → set conservative targets", "C", "F"),
    ]),
]
DEFAULT_PAIRS = ["NQ", "ES", "YM", "Gold"]  # edit in Telegram with /addpair and /delpair

# Sent after a run finishes (it is not a checklist section). Edit it in Telegram with /aftermessage.
AFTER_MESSAGE = (
    "Trade management\n\n"
    "Do:\n"
    "- Set alerts to remove limits after a trade is finished.\n"
    "- Trail stops correctly to the EQ of the LTF range after it reaches EQ.\n\n"
    "Don't:\n"
    "- Go breakeven when you anticipate a gap fill."
)
