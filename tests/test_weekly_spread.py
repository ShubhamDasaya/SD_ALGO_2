"""
Weekly trend credit spread (engine 2) - paper flow, restart restore, ladder, expiry exit,
LIVE safety (disabled by default, wing first, CARRYFORWARD, unwind) and reconciliation.
Run:  c:\\shubham\\Python311\\python.exe tests\\test_weekly_spread.py
"""
import os
import sys
import tempfile
from datetime import date, datetime, timedelta, time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import execution.risk_ledger as rl
rl.JOURNAL = os.path.join(tempfile.mkdtemp(), "weekly_journal.csv")
import execution.weekly_spread as ws
ws.STATE_FILE = os.path.join(tempfile.mkdtemp(), "weekly_spread.json")

import angel_connector
from config import Config
Config.LIVE_TRADING_ENABLED = True       # these tests exercise the LIVE code path on fakes
from execution.weekly_spread import WeeklySpreadEngine
from tests.fake_broker import FakeSmartApi, fake_connector
from tests.test_strategies import make_master

REAL_TIME = angel_connector.time
TODAY = date.today()
WED = TODAY + timedelta(days=4)        # test master expiries: today+3, today+10 -> today+4 is exactly 6 days before


def next_trading_day(d: date) -> date:
    nxt = d + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt


NEXT_DAY = next_trading_day(WED)


def setup(mode="PAPER_TRADING"):
    for f in (rl.JOURNAL, ws.STATE_FILE):
        if os.path.exists(f):
            os.remove(f)
    rl._LEDGER = None
    led = rl.get_ledger()
    led.set_mode(mode)
    broker = FakeSmartApi()
    conn = fake_connector(broker)
    m, exp1 = make_master()
    exp = m.nearest_expiry(WED + timedelta(days=1))
    tag = exp.strftime("%d%b%Y").upper()
    for k in range(24000, 26050, 50):
        for t in ("CE", "PE"):
            broker.ltp[f"{tag}{k}{t}"] = 5.0
    broker.ltp[f"{tag}24600PE"], broker.ltp[f"{tag}24400PE"] = 30.0, 12.0    # credit 18 pts
    eng = WeeklySpreadEngine(conn, m, led, mode_getter=lambda: mode)
    eng.set_daily_closes([24800.0] * 25)                                     # spot 25000 above 20d avg -> bull put
    return broker, eng, led, tag


def teardown():
    angel_connector.time = REAL_TIME


def enter(eng):
    return eng.try_enter(25000.0, 14.0, datetime.combine(WED, time(14, 31)))


def test_paper_entry_restore_and_ladder_break_even():
    broker, eng, led, tag = setup()
    assert not eng.try_enter(25000.0, 14.0, datetime.combine(WED - timedelta(days=1), time(14, 31)))  # not Wednesday
    assert enter(eng), eng.last_note
    p = eng.position
    assert p["structure"] == "BULL_PUT" and [l["strike"] for l in p["legs"]] == [24400, 24600]
    assert p["legs"][0]["is_buy"] and p["credit"] == 18.0 and "WEEKLY" in led.open_risk
    assert not enter(eng)                                                     # one spread / one attempt per Wednesday
    # restart: a brand-new engine must find the open spread on disk
    eng2 = WeeklySpreadEngine(eng.conn, eng.inst, led, mode_getter=lambda: "PAPER_TRADING")
    assert eng2.position and eng2.position["label"] == p["label"]
    # +50% of credit (cost 9) -> ladder moves stop to break-even ...
    broker.ltp[f"{tag}24600PE"], broker.ltp[f"{tag}24400PE"] = 12.0, 3.0
    assert eng2.manage(datetime.combine(NEXT_DAY, time(10, 0))) is None
    assert eng2.position["stop_frac"] == 0.0
    # ... market comes back -> exit at break-even instead of a loss
    broker.ltp[f"{tag}24600PE"], broker.ltp[f"{tag}24400PE"] = 31.0, 12.0
    rec = eng2.manage(datetime.combine(NEXT_DAY, time(11, 0)))
    assert rec and rec["reason"] == "BREAK_EVEN_EXIT" and eng2.position is None
    assert "WEEKLY" not in led.open_risk and led.daily_net["SELLING"] != 0
    assert WeeklySpreadEngine(eng.conn, eng.inst, led, mode_getter=lambda: "PAPER_TRADING").position is None


def test_stop_loss_and_missing_quotes():
    broker, eng, led, tag = setup()
    assert enter(eng)
    broker.quotes_down = True
    assert eng.manage(datetime.combine(NEXT_DAY, time(10, 0))) is None   # no data -> no exit
    assert eng.position["stale_quotes"] == 1
    broker.quotes_down = False
    broker.ltp[f"{tag}24600PE"], broker.ltp[f"{tag}24400PE"] = 60.0, 25.0            # cost 35 -> loss ~0.94x credit
    rec = eng.manage(datetime.combine(NEXT_DAY, time(10, 5)))
    assert rec and rec["reason"] == "STOP_LOSS"


def test_expiry_day_exit():
    broker, eng, led, tag = setup()
    assert enter(eng)
    exp = date.fromisoformat(eng.position["expiry"])
    assert eng.manage(datetime.combine(exp, time(15, 0))) is None
    rec = eng.manage(datetime.combine(exp, Config.SELL_WEEKLY_EXPIRY_EXIT))
    assert rec and rec["reason"] == "EXPIRY_EXIT"


def test_live_is_disabled_by_default():
    broker, eng, led, tag = setup("LIVE_TRADING")
    assert Config.SELL_WEEKLY_ALLOW_LIVE is False
    assert not enter(eng) and not broker.placed


def test_live_wing_first_carryforward_and_unwind():
    old = Config.SELL_WEEKLY_ALLOW_LIVE
    Config.SELL_WEEKLY_ALLOW_LIVE = True
    try:
        broker, eng, led, tag = setup("LIVE_TRADING")
        broker.script = ["fill", "reject", "fill"]                            # wing ok, short rejected, wing sold back
        assert not enter(eng)
        assert [(o["transactiontype"], o["producttype"]) for o in broker.placed] == \
            [("BUY", "CARRYFORWARD"), ("SELL", "CARRYFORWARD"), ("SELL", "CARRYFORWARD")]
        assert not any(broker.positions.values()) and eng.position is None and not led.global_halt
        broker2, eng2, led2, tag2 = setup("LIVE_TRADING")
        broker2.script = ["fill", "fill", "fill", "fill"]
        assert enter(eng2)
        assert eng2.expected_broker_positions() == {k: v for k, v in broker2.positions.items() if v}
        eng2.close_now("TEST")
        sides = [(o["transactiontype"], o["tradingsymbol"][-7:]) for o in broker2.placed[2:]]
        assert sides[0][0] == "BUY" and "24600" in sides[0][1]               # short bought back FIRST
        assert not any(broker2.positions.values())
    finally:
        Config.SELL_WEEKLY_ALLOW_LIVE = old


def test_open_weekly_risk_does_not_block_intraday_buying():
    broker, eng, led, tag = setup()
    assert enter(eng)
    assert led.open_risk["WEEKLY"][1] > 700                                  # bigger than the intraday day cap ...
    assert led.can_trade(new_risk=670, engine="OPTIONS")                     # ... yet intraday buying still allowed
    assert not led.can_trade(new_risk=Config.SELL_WEEKLY_MAX_LOSS_INR, engine="SELLING")   # but no 2nd spread


def test_reconciliation_counts_carryforward_legs():
    import main as M
    old = Config.SELL_WEEKLY_ALLOW_LIVE
    Config.SELL_WEEKLY_ALLOW_LIVE = True
    try:
        broker, eng, led, tag = setup("LIVE_TRADING")
        broker.script = ["fill", "fill"]
        assert enter(eng)
        rows = broker.position()["data"]
        broker.position = lambda: {"status": True, "data": [dict(r, producttype="CARRYFORWARD") for r in rows]}

        class OM:
            mode = "LIVE_TRADING"
            def expected_broker_positions(self):
                return {}
        bot = M.MasterAlgoBot.__new__(M.MasterAlgoBot)
        bot.order_manager, bot.connector, bot.weekly, bot.alerts, bot._recon_strikes = OM(), eng.conn, eng, [], 0
        bot.stock_engine = type("S", (), {"positions": {}})()
        bot._reconcile(); bot._reconcile()
        assert not bot.alerts and not led.global_halt                         # overnight spread is "known"
    finally:
        Config.SELL_WEEKLY_ALLOW_LIVE = old


if __name__ == "__main__":
    import traceback, logging
    logging.disable(logging.CRITICAL)
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for n, f in tests:
        try:
            f(); print(f"PASS  {n}")
        except Exception:
            failed += 1; print(f"FAIL  {n}"); traceback.print_exc()
        finally:
            teardown()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
