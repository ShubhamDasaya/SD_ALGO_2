"""
Offline tests (no broker, no network) for the 3 engines.
Run:  c:\\shubham\\Python311\\python.exe -m pytest tests -q
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta, date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import execution.risk_ledger as rl
rl.JOURNAL = os.path.join(tempfile.mkdtemp(), "journal.csv")   # never touch the real journal

from config import Config
Config.LIVE_TRADING_ENABLED = True       # these tests exercise the LIVE code path on fakes
from instruments import InstrumentMaster
from strategy.index_engine import IndexEngine
from execution.order_manager import OrderManager
from strategy.stock_intraday import StockSetup, evaluate_entry, manage_position, position_qty, equity_charges
from execution.stock_engine import StockIntradayEngine

DAY = datetime(2026, 11, 26)          # a Thursday


def fresh_ledger():
    if os.path.exists(rl.JOURNAL):
        os.remove(rl.JOURNAL)          # each test starts with an empty day (charges / P&L)
    rl._LEDGER = None
    return rl.get_ledger()


# ----------------------------------------------------------------------------
def make_master():
    exp1 = (date.today() + timedelta(days=3)).strftime("%d%b%Y").upper()
    exp2 = (date.today() + timedelta(days=10)).strftime("%d%b%Y").upper()
    items = [{"token": "F1", "symbol": "NIFTYFUT", "name": "NIFTY", "expiry": exp1, "strike": "-1",
              "lotsize": "65", "instrumenttype": "FUTIDX", "exch_seg": "NFO"},
             {"token": "S1", "symbol": "ABC-EQ", "name": "ABC", "expiry": "", "strike": "-1", "lotsize": "1",
              "instrumenttype": "", "exch_seg": "NSE", "tick_size": "5"},
             {"token": "SF", "symbol": "ABCFUT", "name": "ABC", "expiry": exp1, "strike": "-1", "lotsize": "500",
              "instrumenttype": "FUTSTK", "exch_seg": "NFO"}]
    for exp in (exp1, exp2):
        for k in range(24000, 26050, 50):
            for t in ("CE", "PE"):
                items.append({"token": f"{exp}{k}{t}", "symbol": f"NIFTY{exp}{k}{t}", "name": "NIFTY",
                              "expiry": exp, "strike": f"{k*100}.000000", "lotsize": "65",
                              "instrumenttype": "OPTIDX", "exch_seg": "NFO"})
    m = InstrumentMaster(auto_load=False)
    m.load_from_list(items)
    return m, exp1


def test_instrument_master():
    m, exp1 = make_master()
    o = m.get_option(25000, "CE")
    assert o and o["expiry"] == exp1 and o["lot_size"] == 65 and o["token"] == f"{exp1}25000CE"
    assert m.nifty_lot_size() == 65
    assert [u["name"] for u in m.fno_stock_universe()] == ["ABC"]


# ----------------------------------------------------------------------------
def bar(ts, o, h, l, c, v=0):
    return {"timestamp": ts, "open": o, "high": h, "low": l, "close": c, "volume": v}


def orb_morning(eng, base=25000.0, span=60.0):
    """09:15-09:59 oscillating inside [base-span/2, base+span/2]."""
    for i in range(45):
        ts = DAY.replace(hour=9, minute=15) + timedelta(minutes=i)
        mid = base + (span / 2 - 2) * (1 if (i // 5) % 2 else -1)
        eng.process_candle(bar(ts, mid, min(mid + 2, base + span / 2), max(mid - 2, base - span / 2), mid))


def test_buy_ce_on_trend_breakout():
    eng = IndexEngine()
    eng.set_previous_day(25200, 24800)
    orb_morning(eng)
    assert eng.orb_established is False   # locks on the first bar at/after 10:00
    sig = None
    price = 25000.0
    for i in range(60):                    # 10:00 onwards: grind up, then a big expansion bar
        ts = DAY.replace(hour=10) + timedelta(minutes=i)
        if i < 20:
            o, c = price, price + 0.6
        elif 20 <= i < 25:
            o, c = price, price + 6           # expansion 5m bar 10:20-10:24
        else:
            o, c = price, price + 0.5
        price = c
        eng.set_vwap(25005)
        s = eng.process_candle(bar(ts, o, max(o, c) + 0.2, min(o, c) - 0.2, c), "HYBRID")
        if s:
            sig = s
            break
    assert eng.orb_established
    assert sig and sig["signal"] == "BUY_CE", eng.last_decision
    assert sig["spot_sl"] < sig["spot_entry"]


def test_selling_off_by_default_and_expiry_spread_mode():
    def chop(eng):
        orb_morning(eng, span=70)
        for i in range(200):               # quiet chop 10:00-13:20 around VWAP
            ts = DAY.replace(hour=10) + timedelta(minutes=i)
            mid = 25000 + (8 if i % 2 else -8)
            eng.set_vwap(24995)
            s = eng.process_candle(bar(ts, mid, mid + 3, mid - 3, mid), "SELL_ONLY")
            if s:
                return s, ts
        return None, None
    eng = IndexEngine(); eng.set_vix(14.0); eng.is_expiry_day = True
    assert Config.SELL_MODE != "EXPIRY_SPREAD"
    assert chop(eng)[0] is None                       # default: no INTRADAY selling (weekly spread is a separate engine)
    old = Config.SELL_MODE
    try:
        Config.SELL_MODE = "EXPIRY_SPREAD"
        eng = IndexEngine(); eng.set_vix(14.0); eng.is_expiry_day = False
        assert chop(eng)[0] is None                   # not expiry day -> nothing
        eng = IndexEngine(); eng.set_vix(14.0); eng.is_expiry_day = True
        sig, ts = chop(eng)
        assert sig and sig["signal"] == "HEDGED_SELLING" and sig["structure"] == "BULL_PUT_SPREAD"
        assert sig["short_strike"] < eng.day_low and sig["short_strike"] % 50 == 0
    finally:
        Config.SELL_MODE = old


def test_no_sell_when_vix_high_or_expiry():
    for setup in ("vix", "not_expiry"):
        eng = IndexEngine()
        if setup == "vix":
            eng.set_vix(25.0); eng.is_expiry_day = True
        else:
            eng.set_vix(14.0); eng.is_expiry_day = False
        orb_morning(eng, span=70)
        old = Config.SELL_MODE
        Config.SELL_MODE = "EXPIRY_SPREAD"
        try:
            for i in range(150):
                ts = DAY.replace(hour=10) + timedelta(minutes=i)
                mid = 25000 + (8 if i % 2 else -8)
                assert eng.process_candle(bar(ts, mid, mid + 3, mid - 3, mid), "SELL_ONLY") is None
        finally:
            Config.SELL_MODE = old


# ----------------------------------------------------------------------------
def paper_om():
    fresh_ledger()
    m, _ = make_master()
    om = OrderManager(broker="PAPER", mode="PAPER_TRADING", connector=None, instruments=m)
    om.can_open_new_trade = lambda now=None: om.active_position is None
    om._clock = lambda: DAY.replace(hour=10, minute=30)
    return om


def test_option_buy_ratchet_trail_and_stop():
    om = paper_om()
    assert om.place_option_buy_order("CE", spot_entry=25010, spot_sl=24990)
    p = om.active_position
    assert p["simulated_pricing"] and p["qty"] == 65
    assert p["risk_pts"] <= Config.BUY_RISK_PER_TRADE_INR / 65 + 1e-6
    t = DAY.replace(hour=10, minute=30)
    spot = 25010
    rec = None
    for i in range(12):                    # strong move up: no fixed target, keeps running
        spot += 5
        rec = om.update_position_state(spot, t + timedelta(minutes=i))
        assert rec is None, rec
    p = om.active_position
    assert p["be_active"] and p["current_sl"] >= p["entry_premium"] + 1.0 * p["risk_pts"] - 1e-6    # ladder locked >= +1R
    for i in range(12, 40):                # reversal -> trailing stop takes the profit
        spot -= 4
        rec = om.update_position_state(spot, t + timedelta(minutes=i))
        if rec:
            break
    assert rec and rec["reason"] in ("TRAIL_EXIT", "SPOT_INVALIDATION") and rec["net_pnl"] > 0, rec

    assert om.place_option_buy_order("PE", spot_entry=25000, spot_sl=25020)
    rec = om.update_position_state(25030, t + timedelta(minutes=40))
    assert rec and rec["reason"] in ("STOP_LOSS_HIT", "SPOT_INVALIDATION")
    assert rec["net_pnl"] < 0


def test_credit_spread_paper_and_short_strike_exit():
    om = paper_om()
    ok = om.place_hedged_selling_order(spot_entry=25000, structure="BULL_PUT_SPREAD", short_strike=24850)
    assert ok, "spread should be placed"
    p = om.active_position
    assert p["short_pe"] == 24850 and p["hedge_pe"] == 24850 - Config.SELL_WING_WIDTH_PTS and "short_ce" not in p
    rec = om.update_position_state(p["short_pe"] + 5, DAY.replace(hour=11))
    assert rec and rec["reason"] in ("SHORT_STRIKE_THREATENED", "STOP_LOSS_BREACH")


def test_charge_budget_blocks_extra_trades():
    led = fresh_ledger()
    led.daily_charges = Config.DAILY_CHARGE_BUDGET_INR - 30
    assert not led.can_trade(est_charges=70) and led.can_trade(est_charges=20)


def test_gates_block_outside_hours_and_weekend():
    fresh_ledger()
    om = OrderManager(broker="PAPER", mode="PAPER_TRADING")
    assert not om.can_open_new_trade(DAY.replace(hour=9, minute=40))
    assert om.can_open_new_trade(DAY.replace(hour=10, minute=30))
    assert not om.can_open_new_trade(datetime(2026, 11, 28, 11, 0))        # Saturday


def test_live_blocked_on_simulated_feed():
    fresh_ledger()
    om = OrderManager(broker="PAPER", mode="LIVE_TRADING")
    class S: is_market_closed = False; is_simulated = True
    om.stream_ref = S()
    assert not om.can_open_new_trade(DAY.replace(hour=10, minute=30))


# ----------------------------------------------------------------------------
def test_stock_entry_rules():
    s = StockSetup("ABC", "S1", "ABC-EQ", "LONG", pdh=1010, pdl=980, orb_high=1005, orb_low=995)
    s.bars_5m = [bar(None, 1000, 1001, 999, 1000, 1000) for _ in range(6)]
    b = bar(None, 1005, 1013, 1004, 1012, 4000)
    s.bars_5m.append(b)
    sig = evaluate_entry(s, b, vwap=1003, bar_close_time=DAY.replace(hour=10).time())
    assert sig and sig["side"] == "LONG" and sig["sl"] < 1012 and sig["target"] is None   # trailing, no fixed target
    # below VWAP -> no trade
    s.traded_today = False
    assert evaluate_entry(s, b, vwap=1015, bar_close_time=DAY.replace(hour=10).time()) is None
    # weak volume -> no trade
    weak = bar(None, 1005, 1013, 1004, 1012, 900)
    s.bars_5m[-1] = weak
    assert evaluate_entry(s, weak, vwap=1003, bar_close_time=DAY.replace(hour=10).time()) is None


def test_stock_management_partial_and_trail():
    old_mode = Config.STOCK_EXIT_MODE
    Config.STOCK_EXIT_MODE = "PARTIAL_VWAP"
    try:
        _partial_and_trail()
    finally:
        Config.STOCK_EXIT_MODE = old_mode


def _partial_and_trail():
    pos = {"side": "LONG", "entry": 1000, "sl": 995, "target": 1010, "risk": 5, "qty": 60}
    t = DAY.replace(hour=11).time()
    assert manage_position(pos, 1005.5, 1001, t) == "PARTIAL"
    pos["partial_done"], pos["qty"], pos["sl"] = True, 30, 1000
    assert manage_position(pos, 1007, 1004, t) is None and pos["sl"] >= 1003
    assert manage_position(pos, 1010.5, 1004, t) == "TARGET_HIT"    # explicit target still honoured if set
    pos2 = {"side": "LONG", "entry": 1000, "sl": 1003, "target": None, "risk": 5, "qty": 30, "partial_done": True}
    assert manage_position(pos2, 1030, 1020, t) is None and pos2["sl"] >= 1019        # runner trails VWAP
    assert manage_position(pos2, 1018, 1020, t) == "BREAK_EVEN_EXIT"
    assert position_qty(1000, 5, 15000) == 60
    assert 40 < equity_charges(60, 1000, 1010) < 100     # 2x₹20 brokerage + STT + fees


class FakeConn:
    """Minimal stand-in for AngelConnector."""
    def __init__(self):
        self.ltp, self.vol, self.vwap = 1000.0, 2_000_000.0, 1000.0
    def get_quotes(self, req, mode="FULL"):
        return {"S1": {"symbolToken": "S1", "ltp": self.ltp, "tradeVolume": self.vol, "avgPrice": self.vwap,
                       "percentChange": 3.2}}
    def get_candles(self, exch, token, interval, f, t):
        if interval == "ONE_DAY":
            return [bar(datetime(2026, 11, 10) + timedelta(days=i), 990, 1004, 975, 995, 1_000_000) for i in range(12)]
        start = DAY.replace(hour=9, minute=15)
        return [bar(start + timedelta(minutes=5 * i), 1000, 1005 if i < 3 else 1004, 995, 1000, 50_000) for i in range(6)]
    def place_order(self, *a, **k):
        raise AssertionError("paper mode must never place orders")


def test_stock_engine_end_to_end_paper():
    old_mode = Config.STOCK_EXIT_MODE
    Config.STOCK_EXIT_MODE = "PARTIAL_VWAP"          # this test walks the partial-booking path
    try:
        _stock_e2e()
    finally:
        Config.STOCK_EXIT_MODE = old_mode


def _stock_e2e():
    fresh_ledger()
    m, _ = make_master()
    conn = FakeConn()
    eng = StockIntradayEngine(conn, m, mode_getter=lambda: "PAPER_TRADING")
    now = DAY.replace(hour=9, minute=46)
    eng.poll_once(now)                                    # scan + first (partial) live bar
    assert "S1" in eng.watchlist and eng.watchlist["S1"].orb_high == 1005
    assert eng.watchlist["S1"].rvol >= Config.STOCK_MIN_RVOL
    # 09:50 bar: breakout above ORB high/PDH/VWAP with big volume
    now = DAY.replace(hour=9, minute=50, second=5); eng.poll_once(now)
    conn.ltp, conn.vol = 1012.0, conn.vol + 300_000
    eng.poll_once(DAY.replace(hour=9, minute=54, second=50))
    conn.vol += 10
    eng.poll_once(DAY.replace(hour=9, minute=55, second=2))      # 09:50 bar closes -> entry
    assert "S1" in eng.positions, eng.watchlist["S1"].note
    p = eng.positions["S1"]
    conn.ltp = p["entry"] + p["risk"] * 1.05
    eng.poll_once(DAY.replace(hour=10, minute=5))                 # partial at 1R
    assert eng.positions["S1"]["partial_done"]
    conn.ltp, conn.vwap = p["entry"] + 6 * p["risk"], p["entry"] + 4 * p["risk"]
    eng.poll_once(DAY.replace(hour=10, minute=20))                # runner keeps going, SL trails VWAP
    assert "S1" in eng.positions and eng.positions["S1"]["sl"] > p["entry"]
    conn.ltp = conn.vwap - p["risk"]
    eng.poll_once(DAY.replace(hour=10, minute=35))                # falls below trailed SL -> exit in profit
    assert "S1" not in eng.positions and len(eng.closed_trades) == 2
    assert eng.daily_net > 0


def test_after_hours_candles_ignored():
    eng = IndexEngine()
    eng.set_vwap(25000)
    for m in range(30):                       # flat 08:30-08:59 candles (overnight feed)
        eng.process_candle(bar(DAY.replace(hour=8, minute=30 + m), 25100, 25100, 25100, 25100))
    assert eng.vw_total == 0 and eng.day_high is None and not eng.candles_1m


def test_missing_live_quote_keeps_last_real_price():
    om = paper_om()
    assert om.place_option_buy_order("CE", spot_entry=25010, spot_sl=24990)
    p = om.active_position
    p["simulated_pricing"] = False             # pretend it was priced from real quotes
    last = p["current_premium"]
    om._ltps = lambda toks: {}                 # quote glitch
    om.update_position_state(25012, DAY.replace(hour=10, minute=31))
    assert om.active_position and om.active_position["current_premium"] == last
    assert om.active_position["stale_quotes"] == 1


def test_dashboard_live_switch_needs_typed_confirmation():
    import json, threading, urllib.request, urllib.error
    import dashboard

    class FakeOM:
        mode = "PAPER_TRADING"
        def toggle_trading_mode(self, target=None):
            self.mode = target
            return self.mode

    class FakeBot:
        order_manager = FakeOM()

    srv = dashboard._ExclusiveServer(("127.0.0.1", 0), dashboard.Handler)
    dashboard._BOT = FakeBot()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/api/action"

    def post(body):
        req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
        try:
            return urllib.request.urlopen(req).status
        except urllib.error.HTTPError as e:
            return e.code
    try:
        assert post({"action": "toggle_environment", "mode": "LIVE_TRADING"}) == 400
        assert FakeBot.order_manager.mode == "PAPER_TRADING"
        assert post({"action": "toggle_environment", "mode": "LIVE_TRADING", "confirm": "LIVE"}) == 200
        assert FakeBot.order_manager.mode == "LIVE_TRADING"
    finally:
        srv.shutdown(); srv.server_close(); dashboard._BOT = None


def test_open_risk_room_blocks_stacked_risk():
    led = fresh_ledger()
    led.register_open("OPTIONS", "OPTIONS", 670)
    assert not led.can_trade(new_risk=365, engine="STOCKS")          # 670 + 365 > ₹700 bot cap
    led.release("OPTIONS")
    assert led.can_trade(new_risk=365, engine="STOCKS")
    led.daily_net["OPTIONS"] = -670                                    # realized loss eats the room too
    assert not led.can_trade(new_risk=365, engine="STOCKS")


def test_restart_keeps_first_loss_rule():
    led = fresh_ledger()
    led.record("OPTIONS", Config.ENVIRONMENT, "NIFTY X CE", "OPTION_BUYING", "BUY", 65, 100, 90, -650, 60, "STOP_LOSS_HIT")
    rl._LEDGER = None                                                  # simulate a restart (journal survives)
    m, _ = make_master()
    om = OrderManager(broker="PAPER", mode=Config.ENVIRONMENT, connector=None, instruments=m)
    assert om.trades_today == 1 and om.consecutive_losses == 1 and om.kill_switch_active
    assert not om.can_open_new_trade(DAY.replace(hour=10, minute=30))


def test_paper_losses_do_not_count_for_live():
    led = fresh_ledger()
    led.record("OPTIONS", "PAPER_TRADING", "NIFTY X CE", "OPTION_BUYING", "BUY", 65, 100, 90, -650, 60, "STOP_LOSS_HIT")
    assert led.daily_net["OPTIONS"] < 0
    led.set_mode("LIVE_TRADING")
    assert led.daily_net["OPTIONS"] == 0 and led.entries_today("OPTIONS") == 0
    led.set_mode("PAPER_TRADING")
    assert led.daily_net["OPTIONS"] < 0


def test_fast_disaster_stop():
    om = paper_om()
    assert om.place_option_buy_order("CE", spot_entry=25010, spot_sl=24990)
    p = om.active_position
    p["simulated_pricing"], p["token"] = False, "TOK"
    om._ltps = lambda toks: {"TOK": p["entry_premium"] - 1.0 * p["risk_pts"]}
    assert om.fast_check() is None                                     # 1R inside the minute: leave it to the 1-min SL
    om._ltps = lambda toks: {"TOK": p["entry_premium"] - 1.7 * p["risk_pts"]}
    rec = om.fast_check()
    assert rec and rec["reason"].startswith("DISASTER_STOP") and om.active_position is None
    assert "OPTIONS" not in om.ledger.open_risk


def test_reconciliation_mismatch_halts_everything():
    import main as M

    class Conn:
        rows = []
        def get_real_positions(self):
            return self.rows

    fresh_ledger()
    bot = M.MasterAlgoBot.__new__(M.MasterAlgoBot)
    m, _ = make_master()
    bot.order_manager = OrderManager(broker="PAPER", mode="LIVE_TRADING", connector=None, instruments=m)
    bot.stock_engine = StockIntradayEngine(None, m, mode_getter=lambda: "LIVE_TRADING")
    bot.connector, bot.alerts, bot._recon_strikes = Conn(), [], 0
    bot._reconcile()
    assert not bot.alerts                                              # flat & flat -> fine
    Conn.rows = [{"tradingsymbol": "NIFTY01DEC2625700PE", "netqty": "-65", "producttype": "INTRADAY"}]
    bot._reconcile(); assert not rl.get_ledger().global_halt           # 1st strike tolerated (order-book lag)
    bot._reconcile()
    assert rl.get_ledger().global_halt and bot.order_manager.kill_switch_active and bot.stock_engine.is_paused
    assert bot.alerts and "mismatch" in bot.alerts[0]


def test_profit_ladder_matches_your_example():
    """R = ₹500 (1 lot = 65 qty -> 7.69 premium pts)."""
    from strategy.exits import ladder_lock, ladder_stop_price
    steps, trail = Config.BUY_LADDER, Config.BUY_LADDER_TRAIL
    assert ladder_lock(0.3, steps, trail) is None                 # not yet +0.5R: initial SL (-₹500)
    assert ladder_lock(0.5, steps, trail) == -0.5                 # +₹250  -> SL -₹250
    assert ladder_lock(1.0, steps, trail) == 0.0                  # +₹500  -> break-even (better than your -₹250)
    assert ladder_lock(2.0, steps, trail) == 1.0                  # +₹1,000 -> +₹500 locked
    assert ladder_lock(4.0, steps, trail) == 3.5                  # +₹2,000 -> +₹1,750 locked
    assert ladder_lock(6.0, steps, trail) == 5.5                  # +₹3,000 -> trails to +₹2,750
    assert ladder_lock(3.0, steps, trail) == 1.0                  # stop never moves back
    r = 500 / 65
    be = ladder_stop_price(100.0, r, 100.0 + r, True, steps, trail, be_cost_per_unit=70 / 65)
    assert abs(be - (100.0 + 70 / 65)) < 1e-9                    # break-even includes the charges
    short = ladder_stop_price(1000.0, 5.0, 990.0, False, steps, trail)
    assert short == 1000.0 - 1.0 * 5.0                            # short stock: +2R -> stop locks +1R below entry


def test_stock_ladder_mode():
    old = Config.STOCK_EXIT_MODE
    Config.STOCK_EXIT_MODE = "LADDER"
    try:
        t = DAY.replace(hour=11).time()
        pos = {"side": "LONG", "entry": 1000, "sl": 995, "target": None, "risk": 5, "qty": 60}
        assert manage_position(pos, 1002.5, 1001, t) is None and pos["sl"] == 997.5          # +0.5R -> -0.5R
        assert manage_position(pos, 1010, 1001, t) is None and pos["sl"] >= 1005            # +2R -> +1R
        assert manage_position(pos, 1004.9, 1001, t) == "TRAIL_EXIT"
    finally:
        Config.STOCK_EXIT_MODE = old


def test_live_hard_lock():
    fresh_ledger()
    om = OrderManager(broker="PAPER", mode="PAPER_TRADING")
    Config.LIVE_TRADING_ENABLED = False
    try:
        assert om.toggle_trading_mode("LIVE_TRADING") == "PAPER_TRADING"
    finally:
        Config.LIVE_TRADING_ENABLED = True


if __name__ == "__main__":          # works without pytest too
    import traceback, logging
    logging.disable(logging.CRITICAL)
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for n, f in tests:
        try:
            f(); print(f"PASS  {n}")
        except Exception:
            failed += 1; print(f"FAIL  {n}"); traceback.print_exc()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
