"""
LIVE-mode chaos tests: the real order / risk / reconciliation code runs against a
misbehaving fake Angel One (tests/fake_broker.py). No money, no network.
Run:  c:\\shubham\\Python311\\python.exe tests\\test_live_chaos.py
"""
import os
import sys
import tempfile
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import execution.risk_ledger as rl
rl.JOURNAL = os.path.join(tempfile.mkdtemp(), "chaos_journal.csv")

import angel_connector
from config import Config
Config.LIVE_TRADING_ENABLED = True       # these tests exercise the LIVE code path on fakes
from execution.order_manager import OrderManager
from execution.stock_engine import StockIntradayEngine
from execution.capital import CapitalManager
from strategy.stock_intraday import StockSetup
from tests.fake_broker import FakeSmartApi, fake_connector
from tests.test_strategies import make_master, DAY

REAL_TIME = angel_connector.time


def setup(script=None):
    if os.path.exists(rl.JOURNAL):
        os.remove(rl.JOURNAL)
    rl._LEDGER = None
    led = rl.get_ledger()
    led.set_mode("LIVE_TRADING")
    broker = FakeSmartApi()
    conn = fake_connector(broker)
    m, exp = make_master()
    for k in range(24000, 26050, 50):
        for t in ("CE", "PE"):
            dist = abs(k - 25000)
            broker.ltp[f"{exp}{k}{t}"] = max(120.0 - dist * 0.4, 5.0)
    om = OrderManager(broker="ANGEL_ONE", mode="LIVE_TRADING", connector=conn, instruments=m)
    om._clock = lambda: DAY.replace(hour=10, minute=30)
    broker.script = list(script or [])
    return broker, om, m, exp, led


def teardown():
    angel_connector.time = REAL_TIME


def buy(om):
    return om.place_option_buy_order("CE", spot_entry=25010, spot_sl=24990)


# ----------------------------------------------------------------------------- options
def test_fill_then_exit_reconciles_flat():
    broker, om, m, exp, led = setup(["fill", "fill"])
    assert buy(om)
    sym = om.active_position["symbol"]
    assert broker.positions[sym] == 65 and om.expected_broker_positions() == {sym: 65}
    assert "OPTIONS" in led.open_risk
    rec = om._close_position("TEST_EXIT")
    assert rec and broker.positions[sym] == 0 and om.active_position is None and "OPTIONS" not in led.open_risk


def test_rejected_entry_leaves_nothing():
    broker, om, *_ , led = setup(["reject"])
    assert not buy(om)
    assert om.active_position is None and not led.open_risk and not any(broker.positions.values())
    assert not led.global_halt                                  # a clean reject is not an emergency


def test_slow_fill_is_tracked():
    broker, om, *_ = setup(["slow_fill"])
    assert buy(om) and om.active_position["qty"] == 65


def test_fill_that_lands_during_cancel_is_tracked():
    broker, om, *_ = setup(["late_fill_after_cancel"])
    assert buy(om), "order filled while we tried to cancel -> must be treated as a position"
    assert broker.positions[om.active_position["symbol"]] == 65


def test_partial_fill_halts_everything():
    broker, om, *_ , led = setup(["partial"])
    assert not buy(om)
    assert om.kill_switch_active and led.global_halt
    assert any(q for q in broker.positions.values())            # broker really holds a partial position


def test_lost_order_is_unknown_and_halts():
    broker, om, *_ , led = setup(["lost"])
    assert not buy(om) and led.global_halt


def test_network_error_on_placement_halts():
    broker, om, *_ , led = setup(["net_error"])
    assert not buy(om)
    assert led.global_halt, "order may have reached the exchange -> must halt"
    assert any(q for q in broker.positions.values())


def test_exit_rejected_twice_keeps_position_and_halts():
    broker, om, *_ = setup(["fill", "reject", "reject"])
    assert buy(om)
    assert om._close_position("TEST_EXIT") == {}
    assert om.active_position and om.active_position["exit_failed"] and om.kill_switch_active
    assert om.fast_check() is None                              # no repeated blind exits


def test_quote_outage_never_prices_with_simulator():
    broker, om, *_ = setup(["fill"])
    assert buy(om)
    entry = om.active_position["entry_premium"]
    broker.quotes_down = True
    assert om.update_position_state(25012, DAY.replace(hour=10, minute=31)) is None
    assert om.active_position["current_premium"] == entry and om.active_position["stale_quotes"] == 1


def test_spread_second_leg_rejected_is_unwound():
    broker, om, *_ , led = setup(["fill", "reject", "fill"])   # wing ok, short rejected, wing sold back
    assert not om.place_hedged_selling_order(25000, "BULL_PUT_SPREAD", short_strike=24850)
    assert not any(broker.positions.values()) and not led.global_halt
    assert [p["transactiontype"] for p in broker.placed] == ["BUY", "SELL", "SELL"]   # wing FIRST


def test_spread_unwind_failure_halts():
    broker, om, *_ , led = setup(["fill", "reject", "reject"])
    assert not om.place_hedged_selling_order(25000, "BULL_PUT_SPREAD", short_strike=24850)
    assert led.global_halt and om.kill_switch_active


def test_spread_exit_buys_back_short_first():
    broker, om, *_ = setup(["fill", "fill", "fill", "fill"])
    assert om.place_hedged_selling_order(25000, "BULL_PUT_SPREAD", short_strike=24850)
    om._close_position("TEST_EXIT")
    sides = [(p["transactiontype"], p["tradingsymbol"][-7:]) for p in broker.placed]
    assert sides[2][0] == "BUY" and "24850" in sides[2][1], sides     # short bought back before the wing is sold
    assert not any(broker.positions.values())


def test_mode_switch_refused_with_open_position():
    broker, om, *_ = setup(["fill"])
    assert buy(om)
    assert om.toggle_trading_mode("PAPER_TRADING") == "LIVE_TRADING"


# ----------------------------------------------------------------------------- stocks
def test_stock_partial_fill_halts():
    broker, om, m, exp, led = setup(["partial"])
    conn = om.angel_client
    broker.ltp["S1"] = 1000.0
    eng = StockIntradayEngine(conn, m, mode_getter=lambda: "LIVE_TRADING")
    s = StockSetup("ABC", "S1", "ABC-EQ", "LONG", pdh=990, pdl=980, orb_high=995, orb_low=985)
    eng.watchlist["S1"] = s
    eng._enter(s, {"side": "LONG", "entry": 1000.0, "sl": 995.0, "risk": 5.0, "target": None, "reason": "test"}, 1000.0)
    assert "S1" not in eng.positions and eng.is_paused and led.global_halt


def test_stock_exit_failure_pauses_engine():
    broker, om, m, exp, led = setup(["fill", "reject", "reject"])
    conn = om.angel_client
    broker.ltp["S1"] = 1000.0
    eng = StockIntradayEngine(conn, m, mode_getter=lambda: "LIVE_TRADING")
    s = StockSetup("ABC", "S1", "ABC-EQ", "LONG", pdh=990, pdl=980, orb_high=995, orb_low=985)
    eng.watchlist["S1"] = s
    eng._enter(s, {"side": "LONG", "entry": 1000.0, "sl": 995.0, "risk": 5.0, "target": None, "reason": "test"}, 1000.0)
    assert "S1" in eng.positions
    eng._exit("S1", eng.positions["S1"]["qty"], 994.0, "STOP_LOSS_HIT", final=True)
    assert "S1" in eng.positions and eng.is_paused                # still held -> human must act


# ----------------------------------------------------------------------------- reconciliation & capital
def test_unknown_broker_position_halts_via_reconciliation():
    import main as M
    broker, om, m, exp, led = setup()
    bot = M.MasterAlgoBot.__new__(M.MasterAlgoBot)
    bot.order_manager, bot.connector, bot.alerts, bot._recon_strikes = om, om.angel_client, [], 0
    bot.stock_engine = StockIntradayEngine(om.angel_client, m, mode_getter=lambda: "LIVE_TRADING")
    bot._reconcile(startup=True)
    assert not led.global_halt
    broker.extra_positions = [{"tradingsymbol": "NIFTY99XX25000CE", "netqty": "65", "producttype": "INTRADAY"}]
    bot._reconcile(startup=True)
    assert led.global_halt and bot.alerts


def test_capital_manager_scales_and_protects():
    keep = {k: getattr(Config, k) for k in ("BUY_RISK_PER_TRADE_INR", "MAX_DAILY_LOSS_TOTAL_INR", "MAX_DAILY_LOSS_INR",
                                            "STOCK_MAX_DAILY_LOSS_INR", "MAX_MONTHLY_LOSS_INR", "CAPITAL_OPTIONS_BUY",
                                            "CAPITAL_STOCKS_MIS", "CAPITAL_OPTIONS_SELL", "STOCK_RISK_PER_TRADE_INR",
                                            "SELL_MAX_LOSS_INR", "TOTAL_PORTFOLIO_CAPITAL")}
    try:
        broker, om, m, exp, led = setup()
        cm = CapitalManager(om.angel_client, led)
        snap = cm.apply("PAPER_TRADING")                            # 15k cash + 50k pledge
        assert snap["risk_per_trade"] == 600 and snap["day_cap"] == 700 and snap["buy_cash"] == 15000
        broker.rmsLimit = lambda: {"status": True, "data": {"availablecash": "10000", "collateral": "20000"}}
        snap = cm.apply("LIVE_TRADING")                             # smaller account -> smaller risk
        assert snap["risk_per_trade"] == 360 and snap["day_cap"] == 420 and snap["buy_cash"] == 10000
        broker.rmsLimit = lambda: {"status": True, "data": {"availablecash": "0", "collateral": "0"}}
        assert cm.apply("LIVE_TRADING")["risk_per_trade"] == 360    # bad data never changes / enlarges risk
        broker.rmsLimit = lambda: {"status": True, "data": {"availablecash": "5000", "collateral": "5000"}}
        cm.apply("LIVE_TRADING")
        assert led.global_halt                                      # below minimum equity
    finally:
        for k, v in keep.items():
            setattr(Config, k, v)


def _run_days(mode, days_n=5):
    """Full trading days on REAL 1-min data: IndexEngine -> OrderManager (mode) -> fake broker."""
    import pickle
    from strategy.index_engine import IndexEngine
    from backtest.option_lab import Sim, CAL_K
    from backtest.pricing import Pricer
    import main as M
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "bt_cache.pkl")
    if not os.path.exists(path):
        return None
    d = pickle.load(open(path, "rb"))
    sim = Sim(d, Pricer(CAL_K))
    broker, om, m, exp, led = setup()
    om.mode = mode
    led.set_mode(mode)
    bot = M.MasterAlgoBot.__new__(M.MasterAlgoBot)
    bot.order_manager, bot.connector, bot.alerts, bot._recon_strikes = om, om.angel_client, [], 0
    bot.stock_engine = StockIntradayEngine(om.angel_client, m, mode_getter=lambda: mode)
    tok = {c["token"]: (k, t) for (k, t), cs in m._nifty_opts.items() for c in cs}
    trades = []
    for day in sim.days[-days_n:]:
        led.today_rows, led.daily_net, led.daily_charges, led.open_risk = [], {"OPTIONS": 0.0, "STOCKS": 0.0}, 0.0, {}
        om.trades_today = om.consecutive_losses = 0
        om.kill_switch_active, om.daily_realized_pnl, om.trades_history = False, 0.0, []
        c = sim.ctx(day)
        eng = IndexEngine()
        prev = [x for x in d["nifty_daily"] if x["timestamp"].date() < day]
        eng.set_previous_day(prev[-1]["high"], prev[-1]["low"])
        for b in sim.bars_by_day[day]:
            ts = b["timestamp"] + timedelta(minutes=1)
            om._clock = (lambda t=ts: t)
            for token, (k, t) in tok.items():           # broker quotes = model price of every listed strike near spot
                if abs(k - b["close"]) <= 600:
                    broker.ltp[token] = sim.prem(b["close"], k, t, ts, c)
            eng.set_vix(sim.vix.get(b["timestamp"]))
            eng.set_vwap(c.vwap.get(b["timestamp"]))
            if om.active_position:
                om.update_position_state(b["close"], ts)
            sig = eng.process_candle(b, "HYBRID")
            if sig and sig["signal"].startswith("BUY") and om.can_open_new_trade(ts):
                om.place_option_buy_order(sig["signal"][-2:], sig["spot_entry"], sig["spot_sl"], sig["strategy"])
            if b["timestamp"].minute % 5 == 0:
                bot._reconcile()
        trades += [(day, t["symbol"], t["reason"], round(t["net_pnl"])) for t in om.trades_history]
    return trades, bot.alerts, broker, led


def test_five_live_days_on_real_data_stay_reconciled():
    res = _run_days("LIVE_TRADING")
    if res is None:
        print("   (skipped: data/bt_cache.pkl not present)")
        return
    live_trades, alerts, broker, led = res
    teardown()
    paper_trades, *_ = _run_days("PAPER_TRADING")
    assert not alerts, alerts
    assert not any(broker.positions.values()), broker.positions          # flat at the end of every day
    assert not led.global_halt
    assert [t[:3] for t in live_trades] == [t[:3] for t in paper_trades], (live_trades, paper_trades)
    print(f"   live == paper over 5 days: {live_trades}")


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
