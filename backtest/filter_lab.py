"""
===============================================================================
FILTER LAB - do indicators help AS FILTERS on top of the price-action entry?
===============================================================================
  python -m backtest.filter_lab

The entry stays price action (ORB breakout + VWAP). Each indicator is only allowed
to SKIP trades. A filter is "robust" only if it improves P&L in each of the three
time-thirds separately and keeps most of the trades - otherwise it is curve-fitting.

Filters (computed on the 5-minute NIFTY chart unless noted, at the entry bar):
  ADX>20 · RSI side (>55 CE / <45 PE) · Supertrend(10,3) agrees · EMA20 slope agrees ·
  Bollinger squeeze-breakout (width rising) · ATR expansion · daily trend (above/below
  20-day SMA) · gap agrees · VIX not falling for PE / not rising for CE · breakout-bar
  volume (NIFTYBEES) >= 1.5x · entry before 11:30 · not expiry week's last 2 days
Also prints the "green-dot" table: market conditions on winning vs losing trades.
===============================================================================
"""
import glob
import pickle
import statistics
from datetime import timedelta, time

from backtest.option_lab import Sim, P, CAL_K, stats
from backtest.pricing import Pricer


# ----------------------------------------------------------------------------- indicators
def ema(vals, n):
    k, out, e = 2 / (n + 1), [], None
    for v in vals:
        e = v if e is None else e + k * (v - e)
        out.append(e)
    return out


def rsi(closes, n=14):
    out, ag, al = [None] * len(closes), None, None
    for i in range(1, len(closes)):
        ch = closes[i] - closes[i - 1]
        g, l_ = max(ch, 0), max(-ch, 0)
        if i <= n:
            ag = (ag or 0) + g / n; al = (al or 0) + l_ / n
            continue
        ag = (ag * (n - 1) + g) / n; al = (al * (n - 1) + l_) / n
        out[i] = 100 - 100 / (1 + ag / al) if al else 100
    return out


def atr_adx(bars, n=14):
    trs, pdm, mdm = [], [], []
    for i, b in enumerate(bars):
        if i == 0:
            trs.append(b["high"] - b["low"]); pdm.append(0); mdm.append(0); continue
        p = bars[i - 1]
        trs.append(max(b["high"] - b["low"], abs(b["high"] - p["close"]), abs(b["low"] - p["close"])))
        up, dn = b["high"] - p["high"], p["low"] - b["low"]
        pdm.append(up if up > dn and up > 0 else 0); mdm.append(dn if dn > up and dn > 0 else 0)
    atr, sp, sm = ema(trs, n), ema(pdm, n), ema(mdm, n)
    dx = [100 * abs(a - b) / (a + b) if (a + b) else 0 for a, b in zip(sp, sm)]
    return atr, ema(dx, n)


def supertrend(bars, atr, mult=3.0):
    direction, fu, fl, out = 1, None, None, []
    for i, b in enumerate(bars):
        mid = (b["high"] + b["low"]) / 2
        up, lo = mid + mult * atr[i], mid - mult * atr[i]
        fu = up if fu is None or up < fu or bars[i - 1]["close"] > fu else fu
        fl = lo if fl is None or lo > fl or bars[i - 1]["close"] < fl else fl
        if b["close"] > fu:
            direction = 1
        elif b["close"] < fl:
            direction = -1
        out.append(direction)
    return out


def build_5m(sim, bees):
    bars = []
    for day in sim.days:
        cur = None
        for b in sim.bars_by_day[day]:
            k = b["timestamp"].replace(minute=b["timestamp"].minute // 5 * 5)
            v = (bees.get(b["timestamp"]) or {}).get("volume", 0)
            if cur is None or cur["start"] != k:
                if cur:
                    bars.append(cur)
                cur = {"start": k, "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"], "vol": v}
            else:
                cur["high"], cur["low"], cur["close"] = max(cur["high"], b["high"]), min(cur["low"], b["low"]), b["close"]
                cur["vol"] += v
        bars.append(cur)
    closes = [b["close"] for b in bars]
    e20, r14 = ema(closes, 20), rsi(closes)
    atr, adx = atr_adx(bars)
    st = supertrend(bars, atr)
    for i, b in enumerate(bars):
        win = closes[max(0, i - 19):i + 1]
        m = statistics.mean(win); sd = statistics.pstdev(win) if len(win) > 1 else 0
        b.update(ema20=e20[i], ema_slope=e20[i] - e20[i - 3] if i >= 3 else 0, rsi=r14[i], atr=atr[i], adx=adx[i],
                 st=st[i], bbw=4 * sd / m if m else 0, end=b["start"] + timedelta(minutes=5))
        b["bbw_rising"] = i >= 5 and b["bbw"] > statistics.mean(x["bbw"] for x in bars[i - 5:i])
        b["atr_exp"] = i >= 20 and atr[i] > 1.2 * statistics.mean(atr[i - 20:i])
        same_day = [x["vol"] for x in bars[max(0, i - 12):i] if x["start"].date() == b["start"].date()]
        b["vol_ratio"] = b["vol"] / statistics.mean(same_day) if same_day and statistics.mean(same_day) else 0
    return {b["end"]: b for b in bars}


def features(sim, d, f5, trade):
    b = f5.get(trade.entry_t)
    if b is None:
        return None
    up = trade.side == "CE"
    day = trade.day
    daily = [x for x in d["nifty_daily"] if x["timestamp"].date() < day]
    sma20 = statistics.mean(x["close"] for x in daily[-20:]) if len(daily) >= 20 else None
    first = sim.bars_by_day[day][0]
    gap = first["open"] - daily[-1]["close"]
    v_now = sim.vix.get(trade.entry_t - timedelta(minutes=1))
    v_open = sim.vix.get(first["timestamp"])
    exp = sim.expiry_for(day)
    sgn = 1 if up else -1
    return {
        "ADX>20": b["adx"] > 20,
        "RSI side": (b["rsi"] or 50) > 55 if up else (b["rsi"] or 50) < 45,
        "Supertrend agrees": b["st"] == sgn,
        "EMA20 slope agrees": b["ema_slope"] * sgn > 0,
        "BB width rising": b["bbw_rising"],
        "ATR expansion": b["atr_exp"],
        "Daily trend agrees": sma20 is not None and (b["close"] > sma20) == up,
        "Gap agrees": gap * sgn > 0,
        "VIX not against": v_now is None or v_open is None or (v_now <= v_open * 1.02 if up else v_now >= v_open * 0.98),
        "Breakout vol >=1.5x": b["vol_ratio"] >= 1.5,
        "Before 11:30": trade.entry_t.time() <= time(11, 30),
        "Not expiry/eve": (exp - day).days >= 2,
        # descriptive only
        "_adx": b["adx"], "_rsi": b["rsi"] or 50, "_vix": v_now or 0, "_gap": gap,
        "_dte": (exp - day).days, "_hour": trade.entry_t.hour, "_wd": day.strftime("%a"),
    }


def evaluate(name, sim, d, f5, p):
    days = sim.days
    n = len(days)
    parts = [days[:n // 3], days[n // 3:2 * n // 3], days[2 * n // 3:]]
    trades = sim.run(p)
    feats = [(t, features(sim, d, f5, t)) for t in trades]
    feats = [(t, f) for t, f in feats if f]
    base = [round(sum(t.net for t, _ in feats if t.day in q)) for q in parts]
    s0 = stats([t for t, _ in feats], days)
    print(f"\n=== {name}: {s0['n']} trades, net ₹{s0['net']}, PF {s0['pf']}, thirds {base}")
    print(f"{'filter':22}{'kept':>6}{'net':>8}{'PF':>6}{'Δnet':>8}   thirds (vs base)              verdict")
    for key in [k for k in feats[0][1] if not k.startswith("_")]:
        kept = [t for t, f in feats if f[key]]
        s = stats(kept, days)
        th = [round(sum(t.net for t in kept if t.day in q)) for q in parts]
        better_all = all(a >= b for a, b in zip(th, base)) and sum(th) > sum(base)
        keep_ratio = len(kept) / max(len(feats), 1)
        verdict = "ROBUST ✓" if better_all and keep_ratio >= 0.6 else ("helps total only" if s["net"] > s0["net"] else "hurts")
        print(f"{key:22}{len(kept):>4}/{len(feats):<2}{s['net']:>7}{s['pf']:>6}{s['net'] - s0['net']:>8}   {str(th):30} {verdict}")
    # green dots
    win = [f for t, f in feats if t.net > 0]
    los = [f for t, f in feats if t.net <= 0]
    print(f"\nGreen-dot table ({len(win)} winners vs {len(los)} losers):")
    for key in ("_adx", "_rsi", "_vix", "_gap", "_dte", "_hour"):
        mw = statistics.mean(f[key] for f in win) if win else 0
        ml = statistics.mean(f[key] for f in los) if los else 0
        print(f"   {key[1:]:5} winners {mw:8.1f} | losers {ml:8.1f}")
    for key in [k for k in feats[0][1] if not k.startswith("_")]:
        pw = 100 * sum(f[key] for f in win) / max(len(win), 1)
        pl = 100 * sum(f[key] for f in los) / max(len(los), 1)
        if abs(pw - pl) >= 20:
            print(f"   '{key}' true on {pw:.0f}% of winners vs {pl:.0f}% of losers")
    return feats


def main():
    d = pickle.load(open(glob.glob("data/bt_long_*.pkl")[0], "rb"))
    sim = Sim(d, Pricer(CAL_K))
    bees = {b["timestamp"]: b for b in d["bees_1m"]}
    f5 = build_5m(sim, bees)
    base = dict(entry="breakout", exit="ladder", ladder=((0.5, -0.5), (1, 0), (2, 1), (4, 3.5)), ladder_trail=0.5,
                risk_inr=600, max_losses=1, day_loss_cap=700)
    evaluate("CHOSEN (trend-day 75% + ladder)", sim, d, f5, P(**base, vwap_trend=0.75))
    evaluate("LOOSE (no trend-day filter) - can a classic indicator replace it?", sim, d, f5, P(**base, vwap_trend=0.0))


if __name__ == "__main__":
    main()
