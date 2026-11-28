"""
===============================================================================
REPLAY PAPER TEST - run the REAL bot engines on past days of REAL Angel data
===============================================================================
  python replay_paper.py --days 5

* NIFTY options : real 1-min NIFTY candles -> IndexEngine + OrderManager.
                  VWAP from NIFTY futures 1-min candles. Premiums from real
                  1-min option candles of the nearest expiry still listed
                  (for older days that is the NEXT weekly, so premiums are a bit
                  higher than that day's weekly). Missing -> simulated (counted).
* Stocks        : real 5-min candles of the whole F&O universe, replayed as
                  4 quotes per bar (O, adverse extreme, other extreme, C) into
                  the unchanged StockIntradayEngine (scanner + entries + exits).
Nothing is sent to the broker. Results -> replay_results.csv (own journal).
===============================================================================
"""
import os
import sys
import argparse
import logging
from datetime import datetime, timedelta, time

import execution.risk_ledger as rl
rl.JOURNAL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "replay_results.csv")

from config import Config
from angel_connector import get_shared_connector
from instruments import InstrumentMaster, NIFTY_INDEX_TOKEN, INDIA_VIX_TOKEN
from strategy.index_engine import IndexEngine
from execution.order_manager import OrderManager
from execution.stock_engine import StockIntradayEngine

logging.basicConfig(level=logging.WARNING, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("Replay")
log.setLevel(logging.INFO)


def fresh_ledger():
    """New trading day: journal rows carry the wall-clock date, so reset the day's counters by hand."""
    rl._LEDGER = None
    led = rl.get_ledger()
    led.daily_net = {"OPTIONS": 0.0, "STOCKS": 0.0}
    led.daily_charges = 0.0
    led.monthly_net = 0.0
    led.global_halt = False
    led.today_rows = []           # each replayed session starts clean (rows carry wall-clock dates)
    led.open_risk = {}
    return led


# ----------------------------------------------------------------------------
# NIFTY OPTIONS REPLAY
# ----------------------------------------------------------------------------
def replay_options_day(conn, master, day, daily_nifty, vix_daily, model=None):
    fresh_ledger()
    d0 = datetime.combine(day, time(9, 15))
    d1 = datetime.combine(day, time(15, 30))
    spot = conn.get_candles("NSE", NIFTY_INDEX_TOKEN, "ONE_MINUTE", d0, d1)
    fut = master.nifty_future()
    futc = {b["timestamp"]: b for b in conn.get_candles("NFO", fut["token"], "ONE_MINUTE", d0, d1)} if fut else {}
    if not spot:
        return [], {}

    eng = IndexEngine()
    prev = [d for d in daily_nifty if d["timestamp"].date() < day]
    if prev:
        eng.set_previous_day(prev[-1]["high"], prev[-1]["low"])
    vd = [v for v in vix_daily if v["timestamp"].date() == day]
    eng.set_vix(vd[0]["open"] if vd else None)
    nexp = master.nearest_expiry()
    eng.is_expiry_day = bool(nexp and day.weekday() == nexp.weekday())

    om = OrderManager(broker="PAPER", mode="PAPER_TRADING", connector=None, instruments=master)
    clock = {"t": d0}
    om._clock = lambda: clock["t"]
    cache, stats = {}, {"real_quotes": 0, "missing_quotes": 0}

    def ltps(tokens):
        out = {}
        for tok in tokens:
            if tok == "0":
                continue
            if model:                          # calibrated Black-Scholes (same as backtest lab)
                k, typ = model["by_token"][tok]
                ts = clock["t"] - timedelta(minutes=1)
                s_ = model["spot"].get(ts); v = model["vix"].get(ts, 15.0)
                if s_:
                    out[tok] = model["pricer"].price(s_, k, typ, ts, model["expiry"](day), v)
                    stats["real_quotes"] += 1
                continue
            if tok not in cache:
                cache[tok] = conn.get_candles("NFO", tok, "ONE_MINUTE", d0, d1)
            px = [b["close"] for b in cache[tok] if b["timestamp"] < clock["t"]]
            if px:
                out[tok] = px[-1]; stats["real_quotes"] += 1
            else:
                stats["missing_quotes"] += 1
        return out
    om._ltps = ltps

    pv = vv = 0.0
    for b in spot:
        t_close = b["timestamp"] + timedelta(minutes=1)
        clock["t"] = t_close
        fb = futc.get(b["timestamp"])
        if fb and fb["volume"] > 0:
            pv += (fb["high"] + fb["low"] + fb["close"]) / 3 * fb["volume"]
            vv += fb["volume"]
            eng.set_vwap(pv / vv - (fb["close"] - b["close"]))
        bar = dict(b, timestamp=b["timestamp"])
        if om.active_position is not None:
            om.update_position_state(b["close"], t_close)
        sig = eng.process_candle(bar, "HYBRID")
        if sig and om.can_open_new_trade(t_close):
            if sig["signal"] == "HEDGED_SELLING":
                om.place_hedged_selling_order(sig["spot_entry"], sig["structure"])
            else:
                om.place_option_buy_order(sig["signal"][-2:], sig["spot_entry"], sig["spot_sl"], sig["strategy"])
    if om.active_position:                       # safety: end of data
        om.update_position_state(spot[-1]["close"], datetime.combine(day, Config.FORCE_EOD_SQUAREOFF))
    ctx = {"pdh": eng.pdh, "pdl": eng.pdl, "orb": (eng.orb_low, eng.orb_high), "vix": eng.india_vix,
           "regime": eng.current_regime, "last": eng.last_decision, **stats}
    return om.trades_history, ctx


# ----------------------------------------------------------------------------
# STOCK REPLAY (historic quotes served to the unchanged engine)
# ----------------------------------------------------------------------------
class ReplayConn:
    def __init__(self, daily, fivemin):
        self.daily, self.fivemin, self.now = daily, fivemin, None

    def _day_bars(self, tok):
        d = self.now.date()
        return [b for b in self.fivemin.get(tok, []) if b["timestamp"].date() == d]   # 1-min bars

    @staticmethod
    def _to_5m(bars):
        out = {}
        for b in bars:
            k = b["timestamp"].replace(minute=b["timestamp"].minute // 5 * 5)
            o = out.get(k)
            if not o:
                out[k] = dict(b, timestamp=k)
            else:
                o["high"], o["low"], o["close"] = max(o["high"], b["high"]), min(o["low"], b["low"]), b["close"]
                o["volume"] += b["volume"]
        return list(out.values())

    def get_quotes(self, req, mode="FULL"):
        out = {}
        for tok in [t for ts in req.values() for t in ts]:
            bars = self._day_bars(tok)
            done = [b for b in bars if b["timestamp"] + timedelta(minutes=1) <= self.now]
            cur = next((b for b in bars if b["timestamp"] <= self.now < b["timestamp"] + timedelta(minutes=1)), None)
            if not done and not cur:
                continue
            vol = sum(b["volume"] for b in done)
            pv = sum((b["high"] + b["low"] + b["close"]) / 3 * b["volume"] for b in done)
            if cur:
                sec = (self.now - cur["timestamp"]).total_seconds()
                up = cur["close"] >= cur["open"]
                path = [cur["open"], cur["low"] if up else cur["high"], cur["high"] if up else cur["low"], cur["close"]]
                idx = 0 if sec < 15 else 1 if sec < 30 else 2 if sec < 45 else 3
                ltp = path[idx]
                part = cur["volume"] * idx / 3
                vol += part
                pv += (cur["high"] + cur["low"] + cur["close"]) / 3 * part
            else:
                ltp = done[-1]["close"]
            prev = [d for d in self.daily.get(tok, []) if d["timestamp"].date() < self.now.date()]
            pc = prev[-1]["close"] if prev else ltp
            out[tok] = {"symbolToken": tok, "ltp": ltp, "tradeVolume": vol, "avgPrice": pv / vol if vol else ltp,
                        "percentChange": (ltp - pc) / pc * 100}
        return out

    def get_candles(self, exch, tok, interval, f, t):
        if interval == "ONE_DAY":
            return [d for d in self.daily.get(tok, []) if d["timestamp"].date() <= self.now.date()]
        return [b for b in self._to_5m(self._day_bars(tok)) if b["timestamp"] + timedelta(minutes=5) <= self.now]

    def place_order(self, *a, **k):
        raise RuntimeError("replay never places orders")


def replay_stocks(conn, master, days):
    uni = master.fno_stock_universe()
    start = datetime.combine(days[0], time(9, 15)) - timedelta(days=30)
    end = datetime.combine(days[-1], time(15, 30))
    log.info(f"Fetching daily + 5-min candles for {len(uni)} F&O stocks (≈{len(uni)*0.8/60:.0f} min)...")
    import pickle
    cache_f = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", f"replay_cache_1m_{days[0]}_{days[-1]}.pkl")
    daily, five = {}, {}
    if os.path.exists(cache_f):
        with open(cache_f, "rb") as f:
            daily, five = pickle.load(f)
        log.info(f"Loaded cached candles for {len(daily)} stocks")
    for i, u in enumerate(uni):
        if daily.get(u["token"]) and five.get(u["token"]):
            continue
        daily[u["token"]] = conn.get_candles("NSE", u["token"], "ONE_DAY", start, end)
        five[u["token"]] = conn.get_candles("NSE", u["token"], "ONE_MINUTE",
                                            datetime.combine(days[0], time(9, 15)), end)
        if i % 50 == 49:
            log.info(f"  ...{i+1}/{len(uni)}")
    os.makedirs(os.path.dirname(cache_f), exist_ok=True)
    with open(cache_f, "wb") as f:
        pickle.dump((daily, five), f)
    log.info(f"Stocks with data: {sum(1 for t in daily if daily[t] and five.get(t))}/{len(uni)}")
    rc = ReplayConn(daily, five)
    results = {}
    for day in days:
        fresh_ledger()
        eng = StockIntradayEngine(rc, master, mode_getter=lambda: "PAPER_TRADING")
        b = datetime.combine(day, time(9, 31))
        endt = datetime.combine(day, time(15, 0))
        while b <= endt:
            for off in (5, 20, 35, 50):         # 4 polls per 1-min bar = O, extreme, extreme, C
                rc.now = b + timedelta(seconds=off)
                eng.poll_once(rc.now)
            b += timedelta(minutes=1)
        results[day] = (eng.scan_log, eng.closed_trades)
    return results


# ----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=5)
    ap.add_argument("--skip-stocks", action="store_true")
    ap.add_argument("--skip-options", action="store_true")
    ap.add_argument("--stock-target-rr", type=float, default=None, help="override STOCK_TARGET_RR (0 = trail)")
    ap.add_argument("--set", action="append", default=[], help="Config override KEY=VALUE (number or HH:MM)")
    ap.add_argument("--pricing", choices=("real", "model"), default="real",
                    help="real = listed option candles (nearest available expiry); model = calibrated BS (backtest)")
    a = ap.parse_args()
    if os.path.exists(rl.JOURNAL):
        os.remove(rl.JOURNAL)
    conn = get_shared_connector()
    if not conn:
        sys.exit("Angel One login required for replay.")
    master = InstrumentMaster()
    now = datetime.now()
    nd = conn.get_candles("NSE", NIFTY_INDEX_TOKEN, "ONE_DAY", now - timedelta(days=40), now)
    vix = conn.get_candles("NSE", INDIA_VIX_TOKEN, "ONE_DAY", now - timedelta(days=40), now)
    days = sorted({d["timestamp"].date() for d in nd})[-a.days:]
    log.info(f"Replaying {len(days)} days: {', '.join(str(d) for d in days)}")

    for kv in a.set:
        k, v = kv.split("=", 1)
        try:
            val = datetime.strptime(v, "%H:%M").time() if ":" in v else float(v)
        except ValueError:
            val = v                                            # plain string (e.g. a mode name)
        setattr(Config, k, val)
        log.info(f"override {k} = {getattr(Config, k)}")
    if a.stock_target_rr is not None:
        Config.STOCK_TARGET_RR = a.stock_target_rr
    total = {"OPTIONS": 0.0, "STOCKS": 0.0}
    print("\n" + "=" * 90 + "\nNIFTY OPTIONS (buy + hedged sell)\n" + "=" * 90)
    model = None
    if a.pricing == "model":
        from backtest.pricing import Pricer
        from backtest.option_lab import CAL_K, Sim
        d0 = datetime.combine(days[0], time(9, 15)); d1 = datetime.combine(days[-1], time(15, 30))
        sp = conn.get_candles("NSE", NIFTY_INDEX_TOKEN, "ONE_MINUTE", d0, d1)
        vx = conn.get_candles("NSE", INDIA_VIX_TOKEN, "ONE_MINUTE", d0, d1)
        by_token = {c["token"]: (int(round(float(c["strike"]) / 100)), c["symbol"][-2:])
                    for cs in master._nifty_opts.values() for c in cs}
        fake = {"nifty_1m": sp, "vix_1m": vx, "fut_1m": [], "nifty_daily": nd, "participant": {},
                "sensex_1m": [], "sensex_daily": []}
        sim = Sim(fake, Pricer(CAL_K))
        model = {"pricer": Pricer(CAL_K), "spot": {b["timestamp"]: b["close"] for b in sp},
                 "vix": {b["timestamp"]: b["close"] for b in vx}, "by_token": by_token, "expiry": sim.expiry_for}
    for d in ([] if a.skip_options else days):
        trades, ctx = replay_options_day(conn, master, d, nd, vix, model)
        net = sum(t["net_pnl"] for t in trades)
        total["OPTIONS"] += net
        print(f"\n{d} {d:%a} | PDH {ctx.get('pdh')} PDL {ctx.get('pdl')} | ORB {ctx.get('orb')} | VIX {ctx.get('vix')} "
              f"| real option quotes {ctx.get('real_quotes')} / missing {ctx.get('missing_quotes')}")
        if not trades:
            print(f"   no trade  -> {ctx.get('last')}")
        for t in trades:
            print(f"   {t['entry_time']}->{t['exit_time']}  {t['type']:<15} {t['symbol']:<38} "
                  f"entry {t['entry_p']:>7} exit {t['exit_p']:>7}  {t['reason']:<24} net ₹{t['net_pnl']:+.0f}")
        print(f"   day net ₹{net:+.0f}")

    if not a.skip_stocks:
        print("\n" + "=" * 90 + "\nSTOCK INTRADAY (gainers LONG / losers SHORT)\n" + "=" * 90)
        for d, (scan, trades) in replay_stocks(conn, master, days).items():
            net = sum(t["net_pnl"] for t in trades)
            total["STOCKS"] += net
            print(f"\n{d} {d:%a} | {scan}")
            for t in trades:
                print(f"   {t.get('entry_time','')}->{t['exit_time']} {t['type']:<12} {t['symbol']:<12} qty {t['qty']:>4} entry {t['entry_p']:>9.2f} "
                      f"exit {t['exit_p']:>9.2f}  {t['reason']:<16} net ₹{t['net_pnl']:+.0f}")
            print(f"   day net ₹{net:+.0f}")

    print("\n" + "=" * 90)
    print(f"TOTAL ({len(days)} days, after charges): OPTIONS ₹{total['OPTIONS']:+.0f} | "
          f"STOCKS ₹{total['STOCKS']:+.0f} | BOT ₹{sum(total.values()):+.0f}")
    print(f"Journal: {rl.JOURNAL}")


if __name__ == "__main__":
    main()
