"""
===============================================================================
OPTION STRATEGY LAB  -  1 month NIFTY (and SENSEX) backtest, net of ALL charges
===============================================================================
  python -m backtest.option_lab            (uses data/bt_cache.pkl)

Spot / VIX / futures / futures-OI / FII data are REAL; option premiums come from
Black-Scholes with IV = VIX x calibrated multiplier (≈7-10% error near ATM vs
real candles). Charges = OrderManager.calculate_charges (STT 0.15%, ₹20/order,
exchange, GST, stamp, 1 pt slippage per leg).

BUY  variants : ORB length, entry style (breakout / retest), futures-OI build-up
                filter, FII bias filter, exit style (fixed 2R / premium trail /
                spot swing trail), all with C2C after +1R.
SELL variants : range-day Iron Condor vs range-edge "fade" credit spread.
Daily limits  : options loss cap, max trades from ₹ charge budget, 2-loss stop.
===============================================================================
"""
import math
import pickle
import itertools
import statistics
from dataclasses import dataclass
from datetime import datetime, date, time, timedelta
from typing import List

from backtest.pricing import Pricer
from execution.order_manager import OrderManager

CAL_K = {-0.02: 0.84, -0.01: 0.82, 0.0: 0.84, 0.005: 0.84, 0.01: 0.86, 0.015: 0.88, 0.02: 0.9, 0.03: 0.9}


# ----------------------------------------------------------------------------
@dataclass
class P:                                    # strategy parameters
    name: str = "base"
    orb_min: int = 45                       # 15 or 45 minute opening range
    entry: str = "breakout"                 # "breakout" | "retest"
    oi_filter: str = "none"                 # "none" | "buildup" (fresh longs for CE / fresh shorts for PE)
    fii_filter: bool = False                # trade only in direction of FII index-futures flow
    exit: str = "prem_trail"                # "fixed2r" | "prem_trail" | "swing"
    risk_inr: float = 500.0
    trail_r: float = 1.0                    # premium trail distance in R
    c2c_r: float = 1.0                      # move SL to cost(+charges) at +1R
    span_idm_mult: float = 0.65
    entry_end: time = time(13, 30)
    exit_time: time = time(14, 45)
    sell: str = "none"                      # "none" | "condor" | "fade"
    sell_target: float = 0.6                # fraction of credit
    sell_loss_inr: float = 600.0
    day_loss_cap: float = 650.0
    charge_budget: float = 200.0
    max_losses: int = 2
    lot: int = 65
    step: int = 50
    cash: float = 15000.0
    use_vwap: bool = True
    strike_offset: int = 0                  # 0 = ATM, 1 = one strike OTM
    tf: int = 5                             # signal candle minutes (1 / 3 / 5)
    confirm: int = 0                        # extra consecutive closes beyond the ORB edge before entry
    entry_start: time = time(10, 0)
    skip_expiry: bool = False               # no option buying on expiry day
    sl_mode: str = "struct"                 # "struct" (ORB/VWAP - buffer) | "candle" (low/high of the breakout candles)
    min_r: float = 4.0                      # smallest premium stop (pts)
    vwap_trend: float = 0.0                 # min share of 1m closes on trade side of VWAP (0 = off)
    lock_r: float = 1.6                     # ratchet: SL locks this many R once +2R is reached
    ladder: tuple = ((1.0, -0.5), (2.0, 1.0), (4.0, 3.5))   # profit ladder: at +trigger R, SL -> lock R
    ladder_trail: float = 0.5               # beyond the last step, trail peak - this many R
    sell_expiry_ok: bool = False            # allow selling on expiry day
    sell_buf_idm: float = 0.2               # short strike distance beyond day extreme (x IDM)
    sell_quiet_min: int = 45
    sell_start: time = time(11, 30)


@dataclass
class Trade:
    day: date
    kind: str
    side: str
    entry_t: datetime
    exit_t: datetime = None
    entry: float = 0.0
    exit: float = 0.0
    gross: float = 0.0
    charges: float = 0.0
    reason: str = ""
    spot_entry: float = 0.0       # for charts / diagnostics
    spot_sl: float = 0.0
    spot_exit: float = 0.0
    strike: int = 0

    @property
    def net(self):
        return self.gross - self.charges


# ----------------------------------------------------------------------------
class DayCtx:
    def __init__(self, day, bars, vix, fut, fut_oi, pdh, pdl, fii_bias, expiry, bees=None):
        self.day, self.bars, self.vix, self.fut = day, bars, vix, fut
        self.fut_oi, self.pdh, self.pdl, self.fii_bias, self.expiry = fut_oi, pdh, pdl, fii_bias, expiry
        self.vwap = {}
        pv = vv = 0.0
        if not fut and bees:                    # NIFTYBEES volume -> VWAP, scaled onto index
            rs = rn = 0.0
            for b in bars:
                e = bees.get(b["timestamp"])
                if e and e["volume"] > 0 and e["close"] > 0:
                    pv += (e["high"] + e["low"] + e["close"]) / 3 * e["volume"]
                    vv += e["volume"]
                    rs += b["close"] / e["close"]; rn += 1     # running-mean ratio (per-minute ratio was noisy)
                    self.vwap[b["timestamp"]] = pv / vv * (rs / rn)
        for b in bars:
            f = fut.get(b["timestamp"])
            if f and f["volume"] > 0:
                pv += (f["high"] + f["low"] + f["close"]) / 3 * f["volume"]
                vv += f["volume"]
                self.vwap[b["timestamp"]] = pv / vv - (f["close"] - b["close"])

    def oi_state(self, ts, lookback=30):
        """'LONG_BUILDUP' | 'SHORT_COVERING' | 'SHORT_BUILDUP' | 'LONG_UNWINDING' | None, from futures."""
        pts = [(t, v) for t, v in self.fut_oi if t <= ts]
        if len(pts) < lookback // 5 + 1:
            return None
        (t0, oi0), (t1, oi1) = pts[-(lookback // 5 + 1)], pts[-1]
        f0, f1 = self.fut.get(t0), self.fut.get(t1)
        if not f0 or not f1:
            return None
        dp, doi = f1["close"] - f0["close"], (oi1 - oi0) / max(oi0, 1)
        if abs(doi) < 0.002:
            return None
        if dp > 0:
            return "LONG_BUILDUP" if doi > 0 else "SHORT_COVERING"
        return "SHORT_BUILDUP" if doi > 0 else "LONG_UNWINDING"


# ----------------------------------------------------------------------------
class Sim:
    def __init__(self, data, pricer: Pricer, index="NIFTY"):
        self.d, self.pr, self.index = data, pricer, index
        raw_vix = {b["timestamp"]: b["close"] for b in data["vix_1m"]}
        self.vix, last = {}, None                       # forward-filled: a missing minute keeps the last VIX
        for b in data[("nifty_1m" if index == "NIFTY" else "sensex_1m")]:
            last = raw_vix.get(b["timestamp"], last)
            if last is not None:
                self.vix[b["timestamp"]] = last
                self.vix[b["timestamp"] + timedelta(minutes=1)] = raw_vix.get(b["timestamp"] + timedelta(minutes=1), last)
        self.fut = {b["timestamp"]: b for b in data["fut_1m"]}
        self.bees = {b["timestamp"]: b for b in data.get("bees_1m", [])}
        key = "nifty_1m" if index == "NIFTY" else "sensex_1m"
        dkey = "nifty_daily" if index == "NIFTY" else "sensex_daily"
        self.bars_by_day = {}
        for b in data[key]:
            self.bars_by_day.setdefault(b["timestamp"].date(), []).append(b)
        self.daily = data[dkey]
        self.bars_by_day = {k: v for k, v in self.bars_by_day.items() if len(v) >= 300}   # drop Muhurat / partial
        self.days = sorted(self.bars_by_day)
        self.trading_days = set(self.days)

    def expiry_for(self, day):
        wd = 1 if self.index == "NIFTY" else 3            # NIFTY Tue (NSE), SENSEX Thu (BSE)
        if self.index == "NIFTY" and day < date(2025, 9, 1):
            wd = 3                                         # NIFTY weekly expiry was Thursday until Aug-2025
        d = day + timedelta(days=(wd - day.weekday()) % 7)
        while d <= self.days[-1] and d not in self.trading_days and d >= day:
            d -= timedelta(days=1)                         # holiday -> previous trading day
        if d < day:
            d = day + timedelta(days=(wd - day.weekday()) % 7 + 7)
        return d

    def fii_bias(self, day):
        part = self.d["participant"]
        prev = sorted(x for x in part if x < day)
        if len(prev) < 2:
            return 0
        a, b = part[prev[-2]]["FII"], part[prev[-1]]["FII"]
        net = lambda p: p["Future Index Long"] - p["Future Index Short"]
        ch = net(b) - net(a)
        return 1 if ch > 0 else -1 if ch < 0 else 0

    def ctx(self, day):
        prev = [x for x in self.daily if x["timestamp"].date() < day]
        bars = self.bars_by_day[day]
        fut = self.fut if self.index == "NIFTY" else {}
        oi = [x for x in self.d["fut_oi_5m"] if x[0].date() == day] if self.index == "NIFTY" else []
        return DayCtx(day, bars, self.vix, fut, oi, prev[-1]["high"] if prev else None,
                      prev[-1]["low"] if prev else None, self.fii_bias(day), self.expiry_for(day), self.bees)

    # -------------------------------------------------------------- premium
    def prem(self, spot, strike, opt, ts, c: DayCtx):
        v = c.vix.get(ts) or c.vix.get(ts.replace(second=0)) or 15.0
        return self.pr.price(spot, strike, opt, ts, c.expiry, v)

    # -------------------------------------------------------------- day
    def run_day(self, p: P, day) -> List[Trade]:
        c = self.ctx(day)
        bars = c.bars
        orb_end = (datetime.combine(day, time(9, 15)) + timedelta(minutes=p.orb_min)).time()
        orb = [b for b in bars if b["timestamp"].time() < orb_end]
        if not orb:
            return []
        oh, ol = max(b["high"] for b in orb), min(b["low"] for b in orb)
        span = oh - ol
        trades: List[Trade] = []
        pos = None
        day_net, losses, charges_used = 0.0, 0, 0.0
        b5 = []
        cur5 = None
        broke = {"CE": False, "PE": False}
        used_dir = set()
        est_buy_charges = 60.0
        sold_today = False
        cons = {"CE": 0, "PE": 0}
        side_up = side_n = 0
        vw_cross_t = []
        last_side = None
        day_hi = day_lo = None
        last_ext_t = None

        for i, b in enumerate(bars):
            ts = b["timestamp"] + timedelta(minutes=1)      # bar close
            t = ts.time()
            spot = b["close"]
            vw = c.vwap.get(b["timestamp"]) if p.use_vwap else None
            if vw:
                side_n += 1; side_up += spot > vw
                sd = spot > vw
                if last_side is not None and sd != last_side:
                    vw_cross_t.append(ts)
                last_side = sd
            if day_hi is None or b["high"] > day_hi:
                day_hi, last_ext_t = b["high"], ts
            if day_lo is None or b["low"] < day_lo:
                day_lo, last_ext_t = b["low"], ts
            # ---------------- manage open position
            if pos:
                if pos["kind"] == "BUY":
                    pr = self.prem(spot, pos["strike"], pos["opt"], ts, c)
                    pos["peak"] = max(pos["peak"], pr)
                    R = pos["R"]
                    if p.exit != "ladder" and pos["peak"] >= pos["entry"] + p.c2c_r * R:
                        pos["sl"] = max(pos["sl"], pos["entry"] + est_buy_charges / p.lot)
                    if p.exit == "prem_trail" and pos["peak"] >= pos["entry"] + 1.5 * R:
                        pos["sl"] = max(pos["sl"], pos["peak"] - p.trail_r * R)
                    if p.exit == "ladder":                       # (trigger_R, lock_R) steps, then trail
                        pkR = (pos["peak"] - pos["entry"]) / R
                        lock = None
                        for trig, lk in p.ladder:
                            if pkR >= trig:
                                lock = lk
                        if p.ladder_trail and pkR >= p.ladder[-1][0]:
                            lock = max(lock, pkR - p.ladder_trail)
                        if lock is not None:
                            lvl = pos["entry"] + lock * R + (est_buy_charges / p.lot if lock == 0 else 0)
                            pos["sl"] = max(pos["sl"], lvl)
                    if p.exit == "ratchet" and pos["peak"] >= pos["entry"] + 2 * R:
                        pos["sl"] = max(pos["sl"], pos["entry"] + p.lock_r * R, pos["peak"] - p.trail_r * R)
                    reason = None
                    if t >= p.exit_time:
                        reason = "TIME"
                    elif p.exit == "fixed2r" and pr >= pos["entry"] + 2 * R:
                        reason = "TARGET_2R"
                    elif pr <= pos["sl"]:
                        reason = "C2C/TRAIL" if pos["sl"] >= pos["entry"] else "SL"
                    elif (pos["opt"] == "CE" and spot < pos["spot_sl"]) or (pos["opt"] == "PE" and spot > pos["spot_sl"]):
                        reason = "SPOT_SL"
                    if reason:
                        tr = pos["trade"]
                        tr.exit_t, tr.exit, tr.reason = ts, pr, reason
                        tr.spot_exit = spot
                        tr.gross = (pr - pos["entry"]) * p.lot
                        tr.charges = OrderManager.calculate_charges([{"buy": pos["entry"], "sell": pr}], p.lot)["total_taxes"]
                        trades.append(tr)
                        day_net += tr.net; charges_used += tr.charges
                        losses += tr.net < 0
                        pos = None
                else:                                           # SELL spread / condor
                    cost = sum((-1 if l["buy"] else 1) * self.prem(spot, l["k"], l["opt"], ts, c) for l in pos["legs"])
                    pnl = (pos["credit"] - cost) * p.lot
                    pos["peak_pnl"] = max(pos["peak_pnl"], pnl)
                    reason = None
                    if t >= p.exit_time:
                        reason = "TIME"
                    elif pnl >= p.sell_target * pos["credit"] * p.lot:
                        reason = "TARGET"
                    elif pnl <= -p.sell_loss_inr:
                        reason = "SL"
                    elif pos["peak_pnl"] >= 0.35 * pos["credit"] * p.lot and pnl <= 0.1 * pos["credit"] * p.lot:
                        reason = "C2C"
                    elif any((l["opt"] == "CE" and not l["buy"] and spot >= l["k"] - 15) or
                             (l["opt"] == "PE" and not l["buy"] and spot <= l["k"] + 15) for l in pos["legs"]):
                        reason = "STRIKE_THREAT"
                    if reason:
                        tr = pos["trade"]
                        tr.exit_t, tr.exit, tr.reason = ts, cost, reason
                        tr.gross = pnl
                        legs = []
                        for l in pos["legs"]:
                            ex = self.prem(spot, l["k"], l["opt"], ts, c)
                            legs.append({"buy": l["px"], "sell": ex} if l["buy"] else {"buy": ex, "sell": l["px"]})
                        tr.charges = OrderManager.calculate_charges(legs, p.lot)["total_taxes"]
                        trades.append(tr)
                        day_net += tr.net; charges_used += tr.charges
                        losses += tr.net < 0
                        pos = None

            # ---------------- 5m bars
            k5 = b["timestamp"].replace(minute=b["timestamp"].minute // p.tf * p.tf)
            if cur5 is None or cur5["timestamp"] != k5:
                cur5 = dict(b, timestamp=k5)
            else:
                cur5["high"], cur5["low"], cur5["close"] = max(cur5["high"], b["high"]), min(cur5["low"], b["low"]), b["close"]
            if b["timestamp"].minute % p.tf != p.tf - 1:
                continue
            bar = dict(cur5)
            b5.append(bar)
            cur5 = None
            if pos and pos["kind"] == "BUY" and p.exit == "swing" and pos["sl"] >= pos["entry"]:
                done = [x for x in b5 if x["timestamp"] > pos["trade"].entry_t][-3:]
                if len(done) == 3:
                    pos["spot_sl"] = max(pos["spot_sl"], min(x["low"] for x in done)) if pos["opt"] == "CE" \
                        else min(pos["spot_sl"], max(x["high"] for x in done))
            for opt_ in ("CE", "PE"):                    # consecutive closes beyond the ORB edge
                e_ = oh if opt_ == "CE" else ol
                ok_ = bar["close"] > e_ + 2 if opt_ == "CE" else bar["close"] < e_ - 2
                cons[opt_] = cons[opt_] + 1 if ok_ else 0
            if pos or t < max(orb_end, p.entry_start) or t > p.entry_end:
                continue
            if day_net <= -p.day_loss_cap or losses >= p.max_losses or charges_used + est_buy_charges > p.charge_budget:
                continue
            idm = spot * (c.vix.get(b["timestamp"], 15) / 100) / math.sqrt(252)
            rng = bar["high"] - bar["low"]
            pos_in = (bar["close"] - bar["low"]) / rng if rng > 0 else 0.5

            # ================= BUY =================
            if span <= max(160, p.span_idm_mult * idm) and not (p.skip_expiry and day == c.expiry):
                for opt in ("CE", "PE"):
                    if opt in used_dir:
                        continue
                    up = opt == "CE"
                    edge = oh if up else ol
                    beyond = bar["close"] > edge + 2 if up else bar["close"] < edge - 2
                    vw_ok = vw is None or (bar["close"] > vw if up else bar["close"] < vw)
                    if beyond:
                        broke[opt] = True
                    signal = False
                    if p.entry == "breakout":
                        signal = (beyond and vw_ok and (pos_in >= 0.65 if up else pos_in <= 0.35)
                                  and abs(bar["close"] - edge) <= max(30, 0.5 * span) * (1 + p.confirm)
                                  and cons[opt] >= p.confirm + 1)
                    else:   # retest: after break, a bar dips back to edge/VWAP and closes strong
                        lvl = max(edge, vw or edge) if up else min(edge, vw or edge)
                        touched = bar["low"] <= lvl + 8 if up else bar["high"] >= lvl - 8
                        signal = broke[opt] and touched and vw_ok and \
                                 (bar["close"] > edge and pos_in >= 0.6 if up else bar["close"] < edge and pos_in <= 0.4)
                    if not signal:
                        continue
                    if up and c.pdh and 0 < c.pdh - bar["close"] < 20:
                        continue
                    if not up and c.pdl and 0 < bar["close"] - c.pdl < 20:
                        continue
                    if p.fii_filter and c.fii_bias != 0 and c.fii_bias != (1 if up else -1):
                        continue
                    if p.vwap_trend and side_n:
                        share = side_up / side_n if up else 1 - side_up / side_n
                        if share < p.vwap_trend:
                            continue
                    if p.oi_filter == "buildup":
                        st = c.oi_state(b["timestamp"])
                        if st != ("LONG_BUILDUP" if up else "SHORT_BUILDUP"):
                            continue
                    # strike: ATM, walk OTM if cash short
                    atm = int(round(spot / p.step) * p.step)
                    strike, pr = None, None
                    for j in range(p.strike_offset, p.strike_offset + 3):
                        k = atm + (j * p.step if up else -j * p.step)
                        x = self.prem(spot, k, opt, ts, c)
                        if x * p.lot <= p.cash and x >= 40:
                            strike, pr = k, x
                            break
                    if strike is None:
                        continue
                    spot_sl = (max(edge, vw or edge) - 10) if up else (min(edge, vw or edge) + 10)
                    if p.entry == "retest":
                        spot_sl = (min(bar["low"], edge) - 8) if up else (max(bar["high"], edge) + 8)
                    if p.sl_mode == "candle":
                        recent = b5[-(p.confirm + 1):]
                        spot_sl = (min(x["low"] for x in recent) - 2) if up else (max(x["high"] for x in recent) + 2)
                    R = max(min(p.risk_inr / p.lot, 0.5 * abs(spot - spot_sl) + 2), p.min_r)
                    tr = Trade(day, "BUY", opt, ts, entry=pr, spot_entry=spot, spot_sl=spot_sl, strike=strike)
                    pos = {"kind": "BUY", "opt": opt, "strike": strike, "entry": pr, "R": R, "sl": pr - R,
                           "peak": pr, "spot_sl": spot_sl, "trade": tr}
                    used_dir.add(opt)
                    break
                if pos:
                    continue

            # ================= SELL =================
            if p.sell == "none" or sold_today or t < time(10, 30) or t > time(13, 30):
                continue
            if c.vix.get(b["timestamp"], 15) > 20 or (day == c.expiry and not p.sell_expiry_ok):
                continue
            legs = None
            if p.sell == "spread":
                if t < p.sell_start:
                    continue
                quiet = last_ext_t <= ts - timedelta(minutes=p.sell_quiet_min)
                if quiet and (day_hi - day_lo) <= 1.0 * idm and vw:
                    buf = max(p.sell_buf_idm * idm, 30)
                    bull = spot > vw and (not p.fii_filter or c.fii_bias >= 0)
                    bear = spot < vw and (not p.fii_filter or c.fii_bias <= 0)
                    if bull:
                        sp_ = int(math.floor((day_lo - buf) / 50) * 50)
                        legs = [{"k": sp_, "opt": "PE", "buy": False}, {"k": sp_ - 100, "opt": "PE", "buy": True}]
                    elif bear:
                        sc = int(math.ceil((day_hi + buf) / 50) * 50)
                        legs = [{"k": sc, "opt": "CE", "buy": False}, {"k": sc + 100, "opt": "CE", "buy": True}]
            if p.sell == "afternoon":
                if t < time(11, 30):
                    continue
                crosses = [x for x in vw_cross_t if x >= ts - timedelta(minutes=60)]
                quiet = last_ext_t <= ts - timedelta(minutes=45)
                if (day_hi - day_lo) <= 0.8 * idm and len(crosses) >= 3 and quiet:
                    buf = max(0.2 * idm, 40)
                    sc = int(math.ceil((day_hi + buf) / 50) * 50)
                    sp_ = int(math.floor((day_lo - buf) / 50) * 50)
                    legs = [{"k": sc, "opt": "CE", "buy": False}, {"k": sc + 100, "opt": "CE", "buy": True},
                            {"k": sp_, "opt": "PE", "buy": False}, {"k": sp_ - 100, "opt": "PE", "buy": True}]
            chop = span <= max(85, 0.35 * idm)
            if p.sell in ("condor", "fade") and not chop:
                continue
            if legs:
                pass
            elif p.sell == "condor":
                inside = [x for x in b5[-3:] if ol <= x["close"] <= oh]
                if len(inside) == 3 and (vw is None or abs(bar["close"] - vw) <= 0.35 * span):
                    atm = int(round(spot / p.step) * p.step)
                    em = self.prem(spot, atm, "CE", ts, c) + self.prem(spot, atm, "PE", ts, c)
                    dist = max(em, 100)
                    sc, sp_ = int(math.ceil((spot + dist) / 50) * 50), int(math.floor((spot - dist) / 50) * 50)
                    legs = [{"k": sc, "opt": "CE", "buy": False}, {"k": sc + 100, "opt": "CE", "buy": True},
                            {"k": sp_, "opt": "PE", "buy": False}, {"k": sp_ - 100, "opt": "PE", "buy": True}]
            elif p.sell == "fade":   # fade: rejection at range edge -> credit spread on the rejected side
                if bar["high"] >= oh - 3 and bar["close"] < oh and pos_in <= 0.4:
                    sc = int(math.ceil((oh + 0.3 * span) / 50) * 50)
                    legs = [{"k": sc, "opt": "CE", "buy": False}, {"k": sc + 100, "opt": "CE", "buy": True}]
                elif bar["low"] <= ol + 3 and bar["close"] > ol and pos_in >= 0.6:
                    sp_ = int(math.floor((ol - 0.3 * span) / 50) * 50)
                    legs = [{"k": sp_, "opt": "PE", "buy": False}, {"k": sp_ - 100, "opt": "PE", "buy": True}]
            if not legs:
                continue
            for l in legs:
                l["px"] = self.prem(spot, l["k"], l["opt"], ts, c)
            credit = sum((-1 if l["buy"] else 1) * l["px"] for l in legs)
            if credit < 8:
                continue
            est = 40.0 * len(legs) * 2 / 2 + 20
            if charges_used + est > p.charge_budget + 60:      # spreads get a slightly larger budget
                continue
            tr = Trade(day, "SELL", "+".join(f"{'+' if l['buy'] else '-'}{l['k']}{l['opt']}" for l in legs), ts, entry=credit)
            pos = {"kind": "SELL", "legs": legs, "credit": credit, "peak_pnl": 0.0, "trade": tr}
            sold_today = True
        return trades

    def run(self, p: P, days=None) -> List[Trade]:
        out = []
        for d in (days or self.days):
            out += self.run_day(p, d)
        return out


# ----------------------------------------------------------------------------
def stats(trades: List[Trade], days: List[date]):
    by_day = {d: 0.0 for d in days}
    for t in trades:
        by_day[t.day] += t.net
    eq, peak, dd = 0.0, 0.0, 0.0
    for d in days:
        eq += by_day[d]; peak = max(peak, eq); dd = min(dd, eq - peak)
    wins = [t.net for t in trades if t.net > 0]
    loss = [t.net for t in trades if t.net <= 0]
    return {"n": len(trades), "net": round(sum(by_day.values())), "win%": round(100 * len(wins) / max(len(trades), 1)),
            "pf": round(sum(wins) / abs(sum(loss)), 2) if loss and sum(loss) else float("inf") if wins else 0,
            "avg_win": round(statistics.mean(wins)) if wins else 0, "avg_loss": round(statistics.mean(loss)) if loss else 0,
            "maxDD": round(dd), "worst_day": round(min(by_day.values())), "best_day": round(max(by_day.values())),
            "charges": round(sum(t.charges for t in trades))}


def main():
    d = pickle.load(open("data/bt_cache.pkl", "rb"))
    sim = Sim(d, Pricer(CAL_K))
    days = sim.days
    h1, h2 = days[:len(days) // 2], days[len(days) // 2:]
    print(f"NIFTY {days[0]} .. {days[-1]} ({len(days)} days)  | halves: {h1[0]}-{h1[-1]} / {h2[0]}-{h2[-1]}\n")

    grid = []
    for orb, entry, oi, fii, ex in itertools.product((15, 45), ("breakout", "retest"), ("none", "buildup"),
                                                     (False, True), ("fixed2r", "prem_trail", "swing")):
        grid.append(P(name=f"ORB{orb}|{entry}|OI:{oi}|FII:{'Y' if fii else 'N'}|{ex}",
                      orb_min=orb, entry=entry, oi_filter=oi, fii_filter=fii, exit=ex))
    rows = []
    for p in grid:
        tr = sim.run(p)
        s, a, b = stats(tr, days), stats([t for t in tr if t.day in h1], h1), stats([t for t in tr if t.day in h2], h2)
        rows.append((p, s, a["net"], b["net"]))
    rows.sort(key=lambda r: (min(r[2], r[3]) > 0, r[1]["net"]), reverse=True)
    hdr = f"{'BUY variant':<48}{'n':>4}{'net':>8}{'win%':>6}{'PF':>6}{'avgW':>6}{'avgL':>6}{'maxDD':>7}{'worst':>7}{'H1':>7}{'H2':>7}"
    print(hdr); print("-" * len(hdr))
    for p, s, a, b in rows[:15]:
        print(f"{p.name:<48}{s['n']:>4}{s['net']:>8}{s['win%']:>6}{s['pf']:>6}{s['avg_win']:>6}{s['avg_loss']:>6}"
              f"{s['maxDD']:>7}{s['worst_day']:>7}{a:>7}{b:>7}")
    print("...\nworst 3:")
    for p, s, a, b in rows[-3:]:
        print(f"{p.name:<48}{s['n']:>4}{s['net']:>8}{s['win%']:>6}{s['pf']:>6}")
    return sim, rows


if __name__ == "__main__":
    main()
