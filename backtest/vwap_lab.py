"""
===============================================================================
VWAP SETUPS LAB - trade VWAP itself, with PDH/PDL and the 15-min candle as targets
===============================================================================
  python -m backtest.vwap_lab        (2 years, choose on year 1, check on year 2)

Setups (on closed 3/5-min candles, NIFTY index, VWAP from NIFTYBEES volume):
  RECLAIM   seller trap: a candle closed below VWAP in the last `look` bars, now a strong
            green candle (+volume) closes back above VWAP -> CE.   SL: trap low.
            Target: first level above (15-min high, PDH, day high) at least `min_rr` x risk away.
  LOSS      buyer trap, mirror image -> PE. Targets: 15-min low, PDL, day low.
  PULLBACK  trend day (>= `trend` of closes on one side), price dips to VWAP and the candle
            closes strongly away from it -> trade with the trend. SL: beyond VWAP / candle.
  MEANREV   price stretched >= `stretch` x implied-day-move from VWAP + reversal candle
            -> trade back to VWAP (target = VWAP). SL: the extreme.
Option P&L: ATM weekly via the calibrated pricer, charges incl. slippage, 1 lot, risk <= ₹600,
first loss = done for the day, no expiry-day trades, exit 14:45.
===============================================================================
"""
import glob
import itertools
import math
import os
import pickle
import statistics
from dataclasses import dataclass
from datetime import date, time, timedelta

from backtest.option_lab import Sim, CAL_K
from backtest.pricing import Pricer
from execution.order_manager import OrderManager

LOT = 65
SPLIT = date(2025, 11, 25)


@dataclass
class VP:
    setups: tuple = ("RECLAIM", "LOSS")
    tf: int = 5
    look: int = 3              # bars back to find the trap close
    vmin: float = 0.0          # signal-bar volume vs average (NIFTYBEES)
    body: float = 0.6          # body / range of the signal candle
    min_rr: float = 1.0        # target must be >= min_rr x spot risk away
    trend: float = 0.7         # PULLBACK: share of closes on the trend side
    stretch: float = 0.45      # MEANREV: distance from VWAP in IDM
    start: time = time(9, 30)
    end: time = time(13, 30)
    max_trades: int = 2


def bars_tf(bars, tf):
    out, cur = [], None
    for b in bars:
        k = b["timestamp"].replace(minute=b["timestamp"].minute // tf * tf)
        if cur is None or cur["t"] != k:
            if cur:
                out.append(cur)
            cur = {"t": k, "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"], "end": b["timestamp"]}
        else:
            cur.update(high=max(cur["high"], b["high"]), low=min(cur["low"], b["low"]), close=b["close"], end=b["timestamp"])
    if cur:
        out.append(cur)
    return out


def run_day(sim, day, p: VP, bees):
    if sim.expiry_for(day) == day:
        return []
    c = sim.ctx(day)
    m1 = sim.bars_by_day[day]
    tb = bars_tf(m1, p.tf)
    vol = {}
    for b in tb:
        vol[b["t"]] = sum((bees.get(x["timestamp"]) or {}).get("volume", 0) for x in m1 if b["t"] <= x["timestamp"] <= b["end"])
    first15 = [x for x in m1 if x["timestamp"].time() < time(9, 30)]
    h15, l15 = max(x["high"] for x in first15), min(x["low"] for x in first15)
    trades, losses, i_done = [], 0, -1
    above = n = 0
    for i, b in enumerate(tb):
        vw = c.vwap.get(b["end"])
        if not vw:
            continue
        n += 1; above += b["close"] > vw
        t_close = b["end"] + timedelta(minutes=1)
        if not (p.start <= t_close.time() <= p.end) or i <= i_done or losses or len(trades) >= p.max_trades:
            continue
        rng = b["high"] - b["low"]
        if rng <= 0:
            continue
        body = abs(b["close"] - b["open"]) / rng
        pos_in = (b["close"] - b["low"]) / rng
        prev_v = [vol[x["t"]] for x in tb[max(0, i - 12):i] if vol[x["t"]]]
        vr = vol[b["t"]] / statistics.mean(prev_v) if prev_v else 0
        if vr < p.vmin:
            continue
        day_hi = max(x["high"] for x in tb[:i + 1]); day_lo = min(x["low"] for x in tb[:i + 1])
        idm = b["close"] * c.vix.get(b["end"], 15) / 100 / math.sqrt(252)
        sig = None
        recent = tb[max(0, i - p.look):i]
        for s in p.setups:
            if s == "RECLAIM" and b["close"] > vw and b["close"] > b["open"] and body >= p.body and pos_in >= 0.7 \
                    and any(x["close"] < c.vwap.get(x["end"], vw) for x in recent):
                sig = ("CE", min([x["low"] for x in recent] + [b["low"]]) - 2, [h15, c.pdh, day_hi])
            elif s == "LOSS" and b["close"] < vw and b["close"] < b["open"] and body >= p.body and pos_in <= 0.3 \
                    and any(x["close"] > c.vwap.get(x["end"], vw) for x in recent):
                sig = ("PE", max([x["high"] for x in recent] + [b["high"]]) + 2, [l15, c.pdl, day_lo])
            elif s == "PULLBACK" and n >= 6:
                sh = above / n
                if sh >= p.trend and b["low"] <= vw + 5 and b["close"] > vw and pos_in >= 0.7:
                    sig = ("CE", min(b["low"], vw) - 5, [day_hi, c.pdh])
                elif 1 - sh >= p.trend and b["high"] >= vw - 5 and b["close"] < vw and pos_in <= 0.3:
                    sig = ("PE", max(b["high"], vw) + 5, [day_lo, c.pdl])
            elif s == "MEANREV" and idm:
                if (b["close"] - vw) / idm >= p.stretch and pos_in <= 0.3 and b["close"] < b["open"]:
                    sig = ("PE", day_hi + 2, [vw])
                elif (vw - b["close"]) / idm >= p.stretch and pos_in >= 0.7 and b["close"] > b["open"]:
                    sig = ("CE", day_lo - 2, [vw])
            if sig:
                break
        if not sig:
            continue
        opt, spot_sl, levels = sig
        spot = b["close"]; sg = 1 if opt == "CE" else -1
        risk = (spot - spot_sl) * sg
        if risk <= 3:
            continue
        tgts = sorted([lv for lv in levels if lv and (lv - spot) * sg >= p.min_rr * risk], key=lambda lv: (lv - spot) * sg)
        if not tgts:
            continue
        target = tgts[0]
        strike = int(round(spot / 50) * 50)
        pr = sim.prem(spot, strike, opt, t_close, c)
        if pr < 40 or pr * LOT > 15000:
            continue
        cap = min(600 / LOT, 0.5 * risk + 2)
        ex = reason = None
        for x in m1:
            if x["timestamp"] < t_close:
                continue
            t2 = x["timestamp"] + timedelta(minutes=1)
            px = sim.prem(x["close"], strike, opt, t2, c)
            if (x["close"] - spot_sl) * sg <= 0 or px <= pr - cap * 1.3:
                ex, reason = px, "SL"
            elif (x["close"] - target) * sg >= 0:
                ex, reason = px, "TARGET"
            elif t2.time() >= time(14, 45):
                ex, reason = px, "TIME"
            if ex is not None:
                i_done = next((j for j, y in enumerate(tb) if y["end"] >= x["timestamp"]), len(tb))
                break
        if ex is None:
            continue
        net = (ex - pr) * LOT - OrderManager.calculate_charges([{"buy": pr, "sell": ex}], LOT)["total_taxes"]
        trades.append({"day": day, "t": t_close, "setup": opt, "net": net, "reason": reason,
                       "spot": spot, "sl": spot_sl, "target": target, "entry": pr, "exit": ex,
                       "xt": x["timestamp"] + timedelta(minutes=1), "spot_exit": x["close"], "opt": opt, "strike": strike})
        losses += net < 0
    return trades


def evaluate(sim, p, bees):
    tr = [t for d in sim.days for t in run_day(sim, d, p, bees)]
    y1 = [t["net"] for t in tr if t["day"] < SPLIT]
    y2 = [t["net"] for t in tr if t["day"] >= SPLIT]
    return tr, (len(y1), round(sum(y1))), (len(y2), round(sum(y2))), round(100 * sum(t["net"] > 0 for t in tr) / max(len(tr), 1))


def main():
    d = pickle.load(open(max(glob.glob("data/bt_long_*.pkl"), key=os.path.getsize), "rb"))
    sim = Sim(d, Pricer(CAL_K))
    bees = {b["timestamp"]: b for b in d["bees_1m"]}
    rows = []
    grid = itertools.product((("RECLAIM", "LOSS"), ("PULLBACK",), ("MEANREV",)), (3, 5), (0.0, 1.5),
                             (1.0, 1.5), (time(9, 30), time(10, 0)))
    for setups, tf, vmin, rr, st in grid:
        p = VP(setups=setups, tf=tf, vmin=vmin, min_rr=rr, start=st)
        _, y1, y2, win = evaluate(sim, p, bees)
        rows.append((f"{'+'.join(setups):15} tf{tf} vol>={vmin} rr{rr} {st:%H:%M}", y1, y2, win))
        print(rows[-1], flush=True)
    pickle.dump(rows, open("data/vwap_lab.pkl", "wb"))


if __name__ == "__main__":
    main()
