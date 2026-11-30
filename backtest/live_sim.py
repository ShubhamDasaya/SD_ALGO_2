"""
===============================================================================
LIVE SIMULATOR - the real bot code, minute by minute, against a simulated Angel One
===============================================================================
  python -m backtest.live_sim                 # all history in data/bt_long_*.pkl
  python -m backtest.live_sim --days 60 --chaos 0

What runs (unchanged production modules, in LIVE mode):
    IndexEngine -> OrderManager (option buying)      WeeklySpreadEngine (Wed spread)
    StockIntradayEngine (only on days with stock data)   RiskLedger · CapitalManager
    MasterAlgoBot._reconcile (broker vs bot, every 5 min)
What is simulated:
    * a virtual clock (date.today / datetime.now inside the bot follow the simulation)
    * the broker: quotes (options = Black-Scholes with VIX, calibrated), order fills,
      positions per product, funds, optional chaos (rejects, slow fills, quote outages)
    * history: NSE weekly expiries (Thursday until Aug-2025, Tuesday after), lot 65,
      today's charges and STT for the whole period
    * a RESTART every morning: all objects rebuilt, state restored from journal / disk
INVARIANTS checked every minute (each violation = a bug):
    I1 no naked short option at the broker        I2 no intraday option after 14:46
    I3 no MIS stock after 15:21                   I4 day loss within the caps (+1 trade tolerance)
    I5 option stop never moves down / spread stop never loosens
    I6 entries only inside their windows          I7 broker == bot (reconciliation alerts)
    I8 at most one intraday option position; trades/day within limits
===============================================================================
"""
import argparse
import glob
import os
import pickle
import random
import statistics
import sys
import tempfile
from collections import defaultdict
from datetime import date, datetime, time, timedelta

import angel_connector
import execution.risk_ledger as rl
import execution.order_manager as om_mod
import execution.stock_engine as se_mod
import execution.weekly_spread as ws
import main as main_mod
from backtest.option_lab import CAL_K
from backtest.pricing import Pricer
from config import Config
from execution.capital import CapitalManager
from execution.order_manager import OrderManager
from execution.stock_engine import StockIntradayEngine
from execution.weekly_spread import WeeklySpreadEngine
from strategy.index_engine import IndexEngine
from tests.fake_broker import FakeSmartApi, FakeClock

SIM = {"now": datetime(2025, 1, 1, 9, 0)}
LOT = 65
TUESDAY_SWITCH = date(2025, 9, 1)          # NSE weekly expiry moved from Thursday to Tuesday


# ----------------------------------------------------------------------------- virtual clock
class SimDate(date):
    @classmethod
    def today(cls):
        return SIM["now"].date()


class SimDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        n = SIM["now"]
        return n.replace(tzinfo=tz) if tz else n


def install_clock():
    for mod in (rl, om_mod, se_mod, ws, main_mod):
        if hasattr(mod, "date"):
            mod.date = SimDate
        if hasattr(mod, "datetime"):
            mod.datetime = SimDateTime
    angel_connector.time = FakeClock()


# ----------------------------------------------------------------------------- history-aware instruments
class HistoricalInstruments:
    def __init__(self, trading_days, stock_universe=None):
        self.days = sorted(trading_days)
        self.day_set = set(self.days)
        self.meta = {}                          # tradingsymbol -> (expiry, strike, type)
        self.stocks = stock_universe or []

    def _expiry_for(self, d: date) -> date:
        wd = 3 if d < TUESDAY_SWITCH else 1
        e = d + timedelta(days=(wd - d.weekday()) % 7)
        while e <= self.days[-1] and e not in self.day_set and e > d:
            e -= timedelta(days=1)              # holiday -> previous trading day
        if e < d:
            e = self._expiry_for(d + timedelta(days=7 - (d.weekday() - wd) % 7))
        return e

    def nearest_expiry(self, on_or_after=None):
        return self._expiry_for(on_or_after or SIM["now"].date())

    def is_expiry_day(self, d=None):
        d = d or SIM["now"].date()
        return self._expiry_for(d) == d

    def get_option(self, strike, opt_type, expiry=None):
        exp = expiry or self.nearest_expiry()
        sym = f"NIFTY{exp:%d%b%y}{int(strike)}{opt_type}".upper()
        self.meta[sym] = (exp, int(strike), opt_type)
        return {"symbol": sym, "token": f"O|{exp}|{int(strike)}|{opt_type}", "strike": int(strike), "type": opt_type,
                "expiry": exp.strftime("%d%b%Y").upper(), "lot_size": LOT, "exchange": "NFO"}

    def nifty_lot_size(self, default=LOT):
        return LOT

    def nifty_future(self):
        return None

    def fno_stock_universe(self):
        return self.stocks

    def equity(self, name):
        return next((s for s in self.stocks if s["name"] == name), None)


# ----------------------------------------------------------------------------- simulated broker
class SimBroker(FakeSmartApi):
    def __init__(self, pricer, stock_provider=None, chaos=0.0, seed=7):
        super().__init__()
        self.pr, self.stocks = pricer, stock_provider
        self.spot = self.vix = None
        self.rng = random.Random(seed)
        self.chaos = chaos
        self.products = {}
        self.cash, self.pledge = 15000.0, 50000.0
        self.events = defaultdict(int)

    def option_price(self, token):
        _, e, k, t = token.split("|")
        return round(self.pr.price(self.spot, int(k), t, SIM["now"], date.fromisoformat(e), self.vix), 2)

    def quote(self, token):
        if token.startswith("O|"):
            return self.option_price(token)
        q = self.stocks.get_quotes({"NSE": [token]}).get(token) if self.stocks else None
        return q["ltp"] if q else None

    # ------------------------------------------------ orders
    def placeOrderFullResponse(self, params):
        if not self.script and self.chaos:
            r = self.rng.random()
            if r < self.chaos:
                self.script.append("reject"); self.events["chaos_reject"] += 1
            elif r < 3 * self.chaos:
                self.script.append("slow_fill"); self.events["chaos_slow_fill"] += 1
        px = self.quote(str(params["symboltoken"]))
        if px:
            self.ltp[str(params["symboltoken"])] = px
        self.products[params["tradingsymbol"]] = params["producttype"]
        return super().placeOrderFullResponse(params)

    # ------------------------------------------------ data
    def getMarketData(self, mode, exchangeTokens):
        if self.quotes_down:
            raise ConnectionError("quote service down")
        out = []
        for exch, toks in exchangeTokens.items():
            for t in toks:
                if t.startswith("O|"):
                    p = self.option_price(t)
                    out.append({"symbolToken": t, "ltp": p, "avgPrice": p, "tradeVolume": 0, "opnInterest": 0})
                elif self.stocks:
                    q = self.stocks.get_quotes({"NSE": [t]}).get(t)
                    if q:
                        out.append(q)
        return {"status": True, "data": {"fetched": out}}

    def getCandleData(self, params):
        tok, iv = params["symboltoken"], params["interval"]
        rows = self.stocks.get_candles("NSE", tok, iv, None, None) if self.stocks else []
        return {"status": True, "data": [[b["timestamp"].isoformat(), b["open"], b["high"], b["low"], b["close"],
                                          b["volume"]] for b in rows]}

    def rmsLimit(self):
        return {"status": True, "data": {"availablecash": str(self.cash), "collateral": str(self.pledge)}}

    def position(self):
        rows = [{"tradingsymbol": s, "netqty": str(q), "producttype": self.products.get(s, "INTRADAY")}
                for s, q in self.positions.items() if q]
        return {"status": True, "data": rows}

    def rms_auto_squareoff(self, kind):
        """Broker RMS closes leftover intraday positions (a bot bug if it ever happens)."""
        hit = [s for s, q in self.positions.items() if q and self.products.get(s) == "INTRADAY"
               and (s.startswith("NIFTY") == (kind == "OPT"))]
        for s in hit:
            self.positions[s] = 0
        return hit


# ----------------------------------------------------------------------------- the simulation
class LiveSim:
    def __init__(self, data, chaos=0.0, stock_data=None, journal=None):
        self.d = data
        self.pricer = Pricer(CAL_K)
        self.vix = {b["timestamp"]: b["close"] for b in data["vix_1m"]}
        self.bees = {b["timestamp"]: b for b in data.get("bees_1m", [])}
        self.by_day = defaultdict(list)
        for b in data["nifty_1m"]:
            self.by_day[b["timestamp"].date()].append(b)
        self.days = sorted(k for k, v in self.by_day.items() if len(v) >= 300)
        self.daily = data["nifty_daily"]
        self.stock_conn = stock_data
        uni = []
        if stock_data:
            uni = [{"name": n, "symbol": f"{n}-EQ", "token": t, "exchange": "NSE", "tick_size": 0.05}
                   for t, n in stock_data.names.items()]
        self.inst = HistoricalInstruments(self.days, uni)
        self.broker = SimBroker(self.pricer, stock_data, chaos)
        self.conn = angel_connector.AngelConnector("SIM", "SIM", "0", "SIM")
        self.conn.smart_api, self.conn.is_connected = self.broker, True
        self.journal = journal or os.path.join(tempfile.mkdtemp(), "sim_journal.csv")
        rl.JOURNAL = self.journal
        ws.STATE_FILE = os.path.join(os.path.dirname(self.journal), "weekly_spread.json")
        for f in (self.journal, ws.STATE_FILE):
            if os.path.exists(f):
                os.remove(f)
        self.violations = defaultdict(list)
        self._viol_seen = set()
        self.halts = []
        self.cum_net = 0.0
        self.fixed_capital = False          # True: cash topped up to ₹15k every morning (strategy view)

    def viol(self, kind, msg):
        key = (kind, SIM["now"].date(), msg.split(" (")[0][:40])
        if key in self._viol_seen:                 # one entry per kind / day / subject
            return
        self._viol_seen.add(key)
        if len(self.violations[kind]) < 25:
            self.violations[kind].append(f"{SIM['now']:%Y-%m-%d %H:%M} {msg}")
        else:
            self.violations[kind].append("")

    # ------------------------------------------------ morning: restart everything
    def restart(self, day):
        SIM["now"] = datetime.combine(day, time(8, 50))
        rl._LEDGER = None
        self.led = rl.get_ledger()
        self.led.set_mode("LIVE_TRADING")
        self.broker.cash = 15000.0 if self.fixed_capital else max(15000.0 + self.cum_net, 0.0)
        self.cap = CapitalManager(self.conn, self.led)
        self.cap.apply("LIVE_TRADING")
        self.om = OrderManager(broker="ANGEL_ONE", mode="LIVE_TRADING", connector=self.conn, instruments=self.inst)
        self.om._clock = lambda: SIM["now"]
        self.weekly = WeeklySpreadEngine(self.conn, self.inst, self.led, mode_getter=lambda: "LIVE_TRADING")
        prev = [x for x in self.daily if x["timestamp"].date() < day]
        self.weekly.set_daily_closes([x["close"] for x in prev])
        self.stocks = None
        if self.stock_conn and self.stock_conn.has_day(day):
            self.stock_conn.now = SIM["now"]
            self.stocks = StockIntradayEngine(self.conn, self.inst, mode_getter=lambda: "LIVE_TRADING",
                                              risk_reserve=lambda: self.om.risk_reserve_for_stocks())
        self.eng = IndexEngine()
        if prev:
            self.eng.set_previous_day(prev[-1]["high"], prev[-1]["low"])
        self.eng.is_expiry_day = self.inst.is_expiry_day(day)
        self.bot = main_mod.MasterAlgoBot.__new__(main_mod.MasterAlgoBot)
        self.bot.order_manager, self.bot.stock_engine, self.bot.weekly = self.om, self.stocks or _NoStocks(), self.weekly
        self.bot.connector, self.bot.alerts, self.bot._recon_strikes = self.conn, [], 0

    # ------------------------------------------------ one trading day
    def run_day(self, day):
        self.restart(day)
        last_sl, last_wstop = None, None
        pv = vv = rs = rn = 0.0
        trades_before = len(self.om.trades_history)
        for b in self.by_day[day]:
            ts = b["timestamp"]
            now = ts + timedelta(minutes=1)
            SIM["now"] = now
            self.broker.spot = b["close"]
            self.broker.vix = self.vix.get(ts, self.broker.vix or 15.0)
            self.broker.quotes_down = self.broker.chaos > 0 and self.broker.rng.random() < self.broker.chaos / 2
            if self.broker.quotes_down:
                self.broker.events["chaos_quote_outage"] += 1
            e = self.bees.get(ts)
            if e and e["volume"] > 0 and e["close"] > 0:
                pv += (e["high"] + e["low"] + e["close"]) / 3 * e["volume"]; vv += e["volume"]
                rs += b["close"] / e["close"]; rn += 1
                self.eng.set_vwap(pv / vv * (rs / rn))
            self.eng.set_vix(self.broker.vix)
            # ---- exactly what main.on_1m_candle does
            if self.om.active_position is not None:
                self.om.update_position_state(current_spot=b["close"], current_time=now)
            self.weekly.manage(now)
            self.weekly.try_enter(b["close"], self.eng.india_vix, now)
            sig = self.eng.process_candle(b, self.om.current_strategy_mode)
            if sig and sig["signal"].startswith("BUY") and self.om.can_open_new_trade(now):
                if not (Config.BUY_ENTRY_START <= now.time() <= (datetime.combine(day, Config.BUY_ENTRY_END)
                                                                 + timedelta(minutes=1)).time()):
                    self.viol("I6 entry window", f"buy signal at {now:%H:%M}")
                self.om.place_option_buy_order(sig["signal"][-2:], sig["spot_entry"], sig["spot_sl"], sig["strategy"])
            if self.om.active_position is not None:
                self.om.fast_check(b["close"])
            if self.stocks:
                for sec in (5, 20, 35, 50):
                    SIM["now"] = ts + timedelta(seconds=sec)
                    self.stock_conn.now = SIM["now"]
                    self.stocks.poll_once(SIM["now"])
                SIM["now"] = now
            if ts.minute % 5 == 0:
                self.bot._reconcile()
            self.check_invariants(now, last_sl, last_wstop)
            p = self.om.active_position
            last_sl = (p["symbol"], p["current_sl"]) if p and p["type"] == "OPTION_BUYING" else None
            wp = self.weekly.position
            last_wstop = (wp["label"], wp["stop_frac"]) if wp else None
        # end of day
        for kind, t in (("OPT", time(15, 20)), ("STK", time(15, 20))):
            SIM["now"] = datetime.combine(day, t)
            hit = self.broker.rms_auto_squareoff(kind)
            if hit:
                self.viol("I2/I3 left open at close", f"broker RMS squared off {hit}")
        if self.bot.alerts:
            self.halts += [a for a in self.bot.alerts]
        n_opt = len(self.om.trades_history) - trades_before
        if n_opt > Config.MAX_TRADES_PER_DAY:
            self.viol("I8 trades/day", f"{n_opt} option trades")
        day_net = self.led.daily_net.copy()
        self.cum_net += sum(day_net.values())
        return day_net

    def check_invariants(self, now, last_sl, last_wstop):
        pos = self.broker.positions
        # I1 naked short
        for sym, q in pos.items():
            if q < 0 and sym in self.inst.meta:
                exp, k, t = self.inst.meta[sym]
                hedged = sum(qq for s2, qq in pos.items() if qq > 0 and s2 in self.inst.meta
                             and self.inst.meta[s2][0] == exp and self.inst.meta[s2][2] == t
                             and (self.inst.meta[s2][1] < k if t == "PE" else self.inst.meta[s2][1] > k))
                if hedged < -q:
                    self.viol("I1 NAKED SHORT", f"{sym} {q} (hedge {hedged})")
        # I2 intraday option after 14:46
        if now.time() >= time(14, 46):
            open_intra = [s for s, q in pos.items() if q and s.startswith("NIFTY") and self.broker.products.get(s) == "INTRADAY"]
            if open_intra:
                self.viol("I2 intraday option after 14:46", str(open_intra))
        # I3 stock after 15:21 is checked by the RMS square-off at day end
        # I4 day loss
        tol = 1.6 * Config.BUY_RISK_PER_TRADE_INR
        for eng_name, cap in (("OPTIONS", Config.MAX_DAILY_LOSS_INR), ("STOCKS", Config.STOCK_MAX_DAILY_LOSS_INR),
                              ("SELLING", Config.SELL_WEEKLY_MAX_LOSS_INR)):
            if self.led.daily_net.get(eng_name, 0) < -(cap + tol):
                self.viol("I4 day loss beyond cap", f"{eng_name} {self.led.daily_net[eng_name]:.0f} (cap {cap:.0f})")
        # I5 stops never loosen
        p = self.om.active_position
        if p and last_sl and p["symbol"] == last_sl[0] and p["current_sl"] < last_sl[1] - 1e-6:
            self.viol("I5 option stop moved down", f"{p['symbol']} {last_sl[1]} -> {p['current_sl']}")
        wp = self.weekly.position
        if wp and last_wstop and wp["label"] == last_wstop[0] and wp["stop_frac"] < last_wstop[1] - 1e-9:
            self.viol("I5 spread stop loosened", f"{wp['label']} {last_wstop[1]} -> {wp['stop_frac']}")
        # I7 reconciliation
        if self.bot.alerts:
            for a in self.bot.alerts:
                if "mismatch" in a or "HALTED" in a:
                    self.viol("I7 broker != bot / halt", a[:160])
            self.halts += self.bot.alerts
            self.bot.alerts = []
        # I8 one option position
        intraday_syms = [s for s, q in pos.items() if q > 0 and s.startswith("NIFTY")
                         and self.broker.products.get(s) == "INTRADAY"]
        if len(intraday_syms) > 1:
            self.viol("I8 >1 intraday option position", str(intraday_syms))

    # ------------------------------------------------ whole run
    def run(self, days=None, progress=True):
        days = days or self.days
        install_clock()
        monthly = defaultdict(lambda: defaultdict(float))
        for i, day in enumerate(days):
            net = self.run_day(day)
            for k, v in net.items():
                monthly[day.strftime("%Y-%m")][k] += v
            if progress and i % 20 == 0:
                print(f"  {day} ... cumulative ₹{self.cum_net:+,.0f}", flush=True)
        return monthly


class StockProvider:
    """1-min stock history (replay cache) served as live quotes / candles at SIM time."""
    def __init__(self, path, instruments_master):
        from replay_paper import ReplayConn
        daily, five = pickle.load(open(path, "rb"))
        self.rc = ReplayConn(daily, five)
        self.names = {}
        for u in instruments_master.fno_stock_universe():
            if daily.get(u["token"]) and five.get(u["token"]):
                self.names[u["token"]] = u["name"]
        self.days = {b["timestamp"].date() for bars in five.values() for b in bars[:: 375]}
        self.now = None

    def has_day(self, d):
        return d in self.days

    def get_quotes(self, req, mode="FULL"):
        self.rc.now = self.now
        return self.rc.get_quotes(req, mode)

    def get_candles(self, exch, tok, interval, f, t):
        self.rc.now = self.now
        return self.rc.get_candles(exch, tok, interval, f, t)


class _NoStocks:
    positions = {}
    is_paused = False


# ----------------------------------------------------------------------------- report
def report(sim: LiveSim, monthly):
    import csv
    rows = list(csv.DictReader(open(sim.journal, encoding="utf-8"))) if os.path.exists(sim.journal) else []
    print("\n" + "=" * 92)
    days = getattr(sim, "sim_days", sim.days)
    print(f"LIVE SIMULATION  {days[0]} .. {days[-1]}  ({len(days)} sessions, restart every morning)")
    print("=" * 92)
    print(f"{'month':9}{'options':>10}{'weekly':>10}{'stocks':>10}{'total':>10}")
    for m in sorted(monthly):
        v = monthly[m]
        tot = sum(v.values())
        print(f"{m:9}{v['OPTIONS']:>10,.0f}{v['SELLING']:>10,.0f}{v['STOCKS']:>10,.0f}{tot:>10,.0f}")
    for eng in ("OPTIONS", "SELLING", "STOCKS"):
        r = [float(x["net_pnl"]) for x in rows if x["engine"] == eng and not x["reason"].startswith("PARTIAL")]
        if r:
            eq = pk = dd = 0
            for v in r:
                eq += v; pk = max(pk, eq); dd = min(dd, eq - pk)
            print(f"{eng:8} trades {len(r):4}  net ₹{sum(r):>9,.0f}  win {100 * sum(v > 0 for v in r) / len(r):3.0f}%  "
                  f"avg ₹{statistics.mean(r):>6,.0f}  worst ₹{min(r):>7,.0f}  maxDD ₹{dd:>8,.0f}")
    pos_months = sum(1 for m in monthly if sum(monthly[m].values()) > 0)
    print(f"Months positive: {pos_months}/{len(monthly)} | total ₹{sim.cum_net:+,.0f}")
    print(f"Broker chaos events: {dict(sim.broker.events)}")
    print(f"Halts / alerts raised by the bot: {len(sim.halts)}")
    for h in sim.halts[:5]:
        print("   ", h[:150])
    print("\nINVARIANT VIOLATIONS (each = a bug to fix):", "none ✓" if not sim.violations else "")
    for k, v in sim.violations.items():
        real = [x for x in v if x]
        print(f"  {k}: {len(v)}")
        for x in real[:4]:
            print("     ", x)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=0, help="last N sessions only (0 = all)")
    ap.add_argument("--chaos", type=float, default=0.01, help="per-order reject prob (slow fill = 2x, quote outage = /2)")
    ap.add_argument("--stocks", action="store_true", help="also run the stock engine on days with 1-min stock data")
    ap.add_argument("--fixed-capital", action="store_true", help="top cash up to ₹15k every morning (strategy view)")
    ap.add_argument("--no-weekly", action="store_true")
    ap.add_argument("--no-options", action="store_true")
    a = ap.parse_args()
    Config.SELL_WEEKLY_ALLOW_LIVE = True          # simulate the LIVE path of every engine (simulation only)
    Config.LIVE_TRADING_ENABLED = True
    import logging
    logging.disable(logging.CRITICAL)
    path = max(glob.glob("data/bt_long_*.pkl"), key=os.path.getsize)
    data = pickle.load(open(path, "rb"))
    stocks = None
    if a.stocks:
        from instruments import InstrumentMaster
        cache = max(glob.glob("data/replay_cache_1m_*.pkl"), key=os.path.getsize)
        stocks = StockProvider(cache, InstrumentMaster())
    sim = LiveSim(data, chaos=a.chaos, stock_data=stocks)
    sim.fixed_capital = a.fixed_capital
    if a.no_weekly:
        Config.SELL_MODE = "OFF"
    if a.no_options:
        Config.DEFAULT_STRATEGY_MODE = "SELL_ONLY"
    days = sim.days[-a.days:] if a.days else sim.days
    print(f"Simulating {len(days)} sessions ({days[0]} .. {days[-1]}), chaos={a.chaos}")
    monthly = sim.run(days)
    sim.sim_days = days
    report(sim, monthly)


if __name__ == "__main__":
    sys.exit(main())
