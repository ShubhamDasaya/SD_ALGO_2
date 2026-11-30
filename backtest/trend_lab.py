"""
===============================================================================
TREND LAB — VWAP retest  +  EMA21/VWAP pullback  (5-min stocks, current month)
===============================================================================
  python -m backtest.trend_lab                  # run all variants, print table
  python -m backtest.trend_lab --charts P1      # charts for every trade of variant P1

Pullback setup (LONG; SHORT is the mirror):
  1. EMA21 > VWAP, close > EMA21, VWAP rising over last 6 bars
  2. one of the previous `pb_look` bars dipped into EMA21 (pullback)
  3. trigger: green candle closing above the high of the previous 3 bars,
     body >= body_min, volume >= vol_mult × avg of previous 10 bars
  4. SL: lowest low of the pullback window (bounded min/max %)
Market filter (NIFTY % vs prev close at the signal bar):
  same  : LONG only when NIFTY > 0, SHORT only when NIFTY < 0
  trend : |NIFTY| > band → only that side; inside band → both sides
Fills are conservative: SL is checked before the bar's high/low moves the trail.
===============================================================================
"""
from __future__ import annotations

import argparse
import json
import os
import pickle
import statistics
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from typing import Dict, List, Optional

from backtest.stock_lab import (OUT, StockTrade, _bound_sl, _orb, _to_5m,
                                _trail_sl, _vwap, plot_trade)
from strategy.stock_intraday import equity_charges

NIFTY50 = {"ADANIENT", "ADANIPORTS", "APOLLOHOSP", "ASIANPAINT", "AXISBANK", "BAJAJ-AUTO",
           "BAJFINANCE", "BAJAJFINSV", "BEL", "BHARTIARTL", "CIPLA", "COALINDIA", "DRREDDY",
           "EICHERMOT", "ETERNAL", "GRASIM", "HCLTECH", "HDFCBANK", "HDFCLIFE", "HINDALCO",
           "HINDUNILVR", "ICICIBANK", "INDIGO", "INFY", "ITC", "JIOFIN", "JSWSTEEL", "KOTAKBANK",
           "LT", "M&M", "MARUTI", "MAXHEALTH", "NESTLEIND", "NTPC", "ONGC", "POWERGRID",
           "RELIANCE", "SBILIFE", "SBIN", "SHRIRAMFIN", "SUNPHARMA", "TATACONSUM", "TMPV",
           "TATASTEEL", "TCS", "TECHM", "TITAN", "TRENT", "ULTRACEMCO", "WIPRO"}

LADDER_TIGHT = ((0.5, -0.5), (1.0, 0.0), (2.0, 1.0), (4.0, 3.5))
LADDER_LOOSE = ((1.0, 0.0), (2.0, 1.0), (3.0, 2.0))


@dataclass
class TP:
    mode: str = "pullback"            # retest | pullback | both
    universe: str = "fno"             # fno | nifty50
    picks_per_side: int = 5
    min_rvol: float = 1.5
    min_gap_pct: float = 0.3
    max_gap_pct: float = 99.0
    market: str = "off"               # off | same | trend
    mkt_band: float = 0.3
    vol_mult: float = 1.0
    body_min: float = 0.5
    # retest
    r_start: time = time(9, 30)
    r_end: time = time(11, 0)
    vwap_trend: float = 0.45
    vwap_pct_tol: float = 0.015
    r_body_min: float = 0.60
    pos_in_min: float = 0.60
    # pullback
    p_start: time = time(10, 30)
    p_end: time = time(13, 30)
    pb_look: int = 6
    pb_tol: float = 0.0015
    # risk / exit
    min_sl_pct: float = 0.3
    max_sl_pct: float = 1.2
    risk_inr: float = 300.0
    capital: float = 15000.0
    leverage: float = 5.0
    exit: str = "target"              # target | ema | trail
    target_r: float = 0.0             # 0 → nearest of [ORB, PDH/PDL, 2R] >= min_rr
    min_rr: float = 1.5
    ladder: tuple = LADDER_TIGHT
    trail_r: float = 0.5
    squareoff: time = time(14, 45)


# ═══════════════════════════════ DATA ═════════════════════════════════════════

def _ema(vals: List[float], n: int = 21) -> List[float]:
    k, e, out = 2 / (n + 1), None, []
    for v in vals:
        e = v if e is None else e + k * (v - e)
        out.append(e)
    return out


def load(path_cache: str = "data/trend_lab_prep.pkl"):
    """Per-day 5m bars, VWAP, EMA21 (carried across days), daily bars, names, NIFTY %."""
    src = sorted(f for f in os.listdir("data") if f.startswith("replay_cache_1m_"))[-1]
    if os.path.exists(path_cache) and os.path.getmtime(path_cache) > os.path.getmtime(f"data/{src}"):
        return pickle.load(open(path_cache, "rb"))
    print(f"Preparing {src} …", flush=True)
    master = json.load(open("scrip_master_cache.json"))
    eq = {x["token"]: x["symbol"].replace("-EQ", "") for x in master
          if x["exch_seg"] == "NSE" and x["symbol"].endswith("-EQ")}
    daily, one = pickle.load(open(f"data/{src}", "rb"))
    days_bars, vw, em = {}, {}, {}
    for tok, b1 in one.items():
        if not b1:
            continue
        b5 = _to_5m(b1)
        e = _ema([b["close"] for b in b5])
        em[tok] = {b["timestamp"]: v for b, v in zip(b5, e)}
        per: Dict[date, list] = {}
        for b in b5:
            per.setdefault(b["timestamp"].date(), []).append(b)
        days_bars[tok] = per
        vw[tok] = {d: _vwap(bs) for d, bs in per.items()}
    bt = pickle.load(open("data/bt_cache.pkl", "rb"))
    n5 = _to_5m(bt["nifty_1m"])
    nifty: Dict[date, Dict[datetime, float]] = {}
    prev_close = None
    for d in sorted({b["timestamp"].date() for b in n5}):
        bs = [b for b in n5 if b["timestamp"].date() == d]
        if prev_close:
            nifty[d] = {b["timestamp"]: (b["close"] - prev_close) / prev_close * 100 for b in bs}
        prev_close = bs[-1]["close"]
    data = dict(bars=days_bars, vw=vw, em=em, daily=daily,
                names={t: eq.get(t, t) for t in days_bars}, nifty=nifty)
    pickle.dump(data, open(path_cache, "wb"))
    return data


# ═══════════════════════════════ SCAN ═════════════════════════════════════════

def scan(D, day: date, p: TP, at: Optional[time]) -> List[dict]:
    """Top gainers/losers. at=None → gap at open (09:31 scan); else % change at `at`."""
    rows = []
    for tok, per in D["bars"].items():
        if p.universe == "nifty50" and D["names"][tok] not in NIFTY50:
            continue
        bars = per.get(day)
        prev = [b for b in D["daily"].get(tok, []) if b["timestamp"].date() < day]
        if not bars or len(prev) < 10:
            continue
        avg_daily = statistics.mean(b["volume"] for b in prev[-10:])
        if at is None:
            price = bars[0]["open"]
            vol = sum(b["volume"] for b in bars[:4])
            frac = 0.10
        else:
            upto = [b for b in bars if (b["timestamp"] + timedelta(minutes=5)).time() <= at]
            if not upto:
                continue
            price = upto[-1]["close"]
            vol = sum(b["volume"] for b in upto)
            frac = max(len(upto) * 5 / 375, 0.05)
        pct = (price - prev[-1]["close"]) / prev[-1]["close"] * 100
        rvol = round(vol / max(avg_daily * frac, 1), 2)   # same rounding as stock_lab.scan_day
        if not (p.min_gap_pct <= abs(pct) <= p.max_gap_pct) or rvol < p.min_rvol:
            continue
        rows.append(dict(token=tok, pct=pct, pdh=prev[-1]["high"], pdl=prev[-1]["low"]))
    g = sorted([r for r in rows if r["pct"] > 0], key=lambda r: -r["pct"])[:p.picks_per_side]
    l = sorted([r for r in rows if r["pct"] < 0], key=lambda r: r["pct"])[:p.picks_per_side]
    return [dict(r, side="LONG") for r in g] + [dict(r, side="SHORT") for r in l]


# ═══════════════════════════════ SIGNALS ══════════════════════════════════════

def _vol_ok(bars, i, p) -> bool:
    prev = [b["volume"] for b in bars[max(0, i - 10):i] if b["volume"] > 0]
    return bool(prev) and bars[i]["volume"] >= p.vol_mult * statistics.mean(prev)


def _retest(bars, i, vw, em, L, p):
    b = bars[i]
    t_end = (b["timestamp"] + timedelta(minutes=5)).time()
    if not (p.r_start <= t_end <= p.r_end) or i < 3:
        return None
    v = vw[b["timestamp"]]
    above = sum(1 for x in bars[:i + 1] if x["close"] > vw[x["timestamp"]])
    share = above / (i + 1) if L else 1 - above / (i + 1)
    rng = b["high"] - b["low"]
    if share < p.vwap_trend or rng < b["close"] * 0.0005:
        return None
    body = abs(b["close"] - b["open"]) / rng
    pos = (b["close"] - b["low"]) / rng
    if L:
        ok = (b["low"] <= v * (1 + p.vwap_pct_tol) and b["close"] > v and b["close"] > b["open"]
              and pos >= p.pos_in_min)
        raw = min(b["low"], v)
    else:
        ok = (b["high"] >= v * (1 - p.vwap_pct_tol) and b["close"] < v and b["close"] < b["open"]
              and 1 - pos >= p.pos_in_min)
        raw = max(b["high"], v)
    if not (ok and body >= p.r_body_min and _vol_ok(bars, i, p)):
        return None
    return raw


def _pullback(bars, i, vw, em, L, p):
    b = bars[i]
    t_end = (b["timestamp"] + timedelta(minutes=5)).time()
    if not (p.p_start <= t_end <= p.p_end) or i < max(p.pb_look, 6):
        return None
    ts = b["timestamp"]
    v, e = vw[ts], em[ts]
    v6 = vw[bars[i - 6]["timestamp"]]
    rng = b["high"] - b["low"]
    if rng <= 0 or abs(b["close"] - b["open"]) / rng < p.body_min:
        return None
    look = bars[i - p.pb_look:i]
    if L:
        if not (e > v and b["close"] > e and v > v6 and b["close"] > b["open"]):
            return None
        if not any(x["low"] <= em[x["timestamp"]] * (1 + p.pb_tol) for x in look):
            return None
        if b["close"] <= max(x["high"] for x in bars[i - 3:i]):
            return None
        raw = min(x["low"] for x in look + [b])
    else:
        if not (e < v and b["close"] < e and v < v6 and b["close"] < b["open"]):
            return None
        if not any(x["high"] >= em[x["timestamp"]] * (1 - p.pb_tol) for x in look):
            return None
        if b["close"] >= min(x["low"] for x in bars[i - 3:i]):
            return None
        raw = max(x["high"] for x in look + [b])
    return raw if _vol_ok(bars, i, p) else None


def _mkt_ok(D, day, ts, L, p) -> bool:
    if p.market == "off":
        return True
    n = D["nifty"].get(day, {}).get(ts)
    if n is None:
        return True
    if p.market == "same":
        return n > 0 if L else n < 0
    if abs(n) <= p.mkt_band:
        return True
    return n > 0 if L else n < 0


# ═══════════════════════════════ TRADE ════════════════════════════════════════

def run_one(D, tok, day, side, pdh, pdl, p: TP, kinds) -> Optional[StockTrade]:
    bars = D["bars"][tok][day]
    vw, em = D["vw"][tok][day], D["em"][tok]
    L = side == "LONG"
    s = 1 if L else -1
    sig = None
    for i in range(len(bars)):
        if not _mkt_ok(D, day, bars[i]["timestamp"], L, p):
            continue
        for k in kinds:
            raw = (_retest if k == "retest" else _pullback)(bars, i, vw, em, L, p)
            if raw is not None:
                sig = (i, raw, k)
                break
        if sig:
            break
    if not sig:
        return None
    i, raw, kind = sig
    entry = bars[i]["close"]
    sl, risk = _bound_sl(entry, raw, L, p.min_sl_pct, p.max_sl_pct)
    if risk < 0.05:
        return None
    orb_h, orb_l = _orb(bars, datetime.combine(day, time(9, 15)))
    target = None
    if p.exit == "target":
        if p.target_r > 0:
            target = round(entry + s * p.target_r * risk, 2)
        else:
            lv = [orb_h, pdh] if L else [orb_l, pdl]
            c = [x for x in lv + [entry + s * 2 * risk] if x and (x - entry) * s >= p.min_rr * risk]
            if not c:
                return None
            target = round(min(c, key=lambda x: abs(x - entry)), 2)
    qty = min(int(p.risk_inr // risk), int(p.capital * p.leverage // entry), 1000)
    if qty <= 0:
        return None
    t = StockTrade(day=day, symbol=D["names"][tok], token=tok, side=side,
                   entry_t=bars[i]["timestamp"] + timedelta(minutes=5), entry=entry,
                   sl=sl, risk=risk, target=target or 0.0, qty=qty, peak=entry,
                   orb_h=orb_h, orb_l=orb_l, pdh=pdh, pdl=pdl)
    t.sl_history.append((t.entry_t, sl))
    t.kind = kind
    for b in bars[i + 1:]:
        bt = b["timestamp"] + timedelta(minutes=5)
        hit_sl = b["low"] <= t.sl if L else b["high"] >= t.sl
        if hit_sl:
            px = min(t.sl, b["open"]) if L else max(t.sl, b["open"])
            t.exit_t, t.exit_price = bt, px
            t.reason = "TRAIL_EXIT" if (t.sl - entry) * s > 0.01 * risk else "STOP_LOSS"
            break
        if target and ((L and b["high"] >= target) or (not L and b["low"] <= target)):
            t.exit_t, t.exit_price, t.reason = bt, target, "TARGET"
            break
        if bt.time() >= p.squareoff:
            t.exit_t, t.exit_price, t.reason = bt, b["close"], "EOD"
            break
        if p.exit == "ema" and ((L and b["close"] < em[b["timestamp"]]) or
                                (not L and b["close"] > em[b["timestamp"]])):
            t.exit_t, t.exit_price, t.reason = bt, b["close"], "EMA_EXIT"
            break
        t.peak = max(t.peak, b["high"]) if L else min(t.peak, b["low"])
        new = _trail_sl(entry, risk, t.peak, L, p.ladder, p.trail_r)
        t.sl = max(t.sl, new) if L else min(t.sl, new)
        t.sl_history.append((bt, t.sl))
    if t.exit_t is None:
        return None
    t.gross = round((t.exit_price - entry) * qty * s, 2)
    t.charges = round(equity_charges(qty, entry, t.exit_price), 2)
    return t


def run_all(D, p: TP) -> List[StockTrade]:
    days = sorted(D["nifty"])
    trades = []
    for day in days:
        picks: Dict[str, dict] = {}
        if p.mode in ("retest", "both"):
            for r in scan(D, day, p, None):
                picks.setdefault(r["token"], dict(r, kinds=["retest"]))
        if p.mode in ("pullback", "both"):
            for r in scan(D, day, p, p.p_start):
                if r["token"] in picks and picks[r["token"]]["side"] == r["side"]:
                    picks[r["token"]]["kinds"].append("pullback")
                else:
                    picks.setdefault(r["token"], dict(r, kinds=["pullback"]))
        for tok, r in picks.items():
            if day not in D["bars"].get(tok, {}):
                continue
            t = run_one(D, tok, day, r["side"], r["pdh"], r["pdl"], p, r["kinds"])
            if t:
                trades.append(t)
    return trades


def stats(trades: List[StockTrade], days: List[date]) -> dict:
    net = sum(t.net for t in trades)
    eq = peak = dd = 0.0
    for t in sorted(trades, key=lambda t: t.entry_t):
        eq += t.net
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    mid = days[len(days) // 2]
    return dict(n=len(trades), win=sum(t.net > 0 for t in trades),
                sl=sum(t.reason == "STOP_LOSS" for t in trades), net=net, dd=dd,
                h1=sum(t.net for t in trades if t.day < mid),
                h2=sum(t.net for t in trades if t.day >= mid))


def variants() -> Dict[str, TP]:
    base_r = TP(mode="retest", ladder=LADDER_TIGHT, max_sl_pct=1.5)
    base_p = TP(mode="pullback")
    v = {
        "R0 retest (old, conservative fill)": base_r,
        "R1 retest + NIFTY same": replace(base_r, market="same"),
        "R2 retest + NIFTY trend": replace(base_r, market="trend"),
        "R3 retest + vol1.2 + gap<=5": replace(base_r, vol_mult=1.2, max_gap_pct=5),
        "R4 R3 + NIFTY trend": replace(base_r, vol_mult=1.2, max_gap_pct=5, market="trend"),
        "R5 R3 + target3R loose": replace(base_r, vol_mult=1.2, max_gap_pct=5, target_r=3, ladder=LADDER_LOOSE, trail_r=1.0),
        "P0 pullback": base_p,
        "P1 pullback + NIFTY same": replace(base_p, market="same"),
        "P2 pullback + NIFTY trend": replace(base_p, market="trend"),
        "P3 pullback NIFTY50 only": replace(base_p, universe="nifty50"),
        "P4 pullback + EMA exit": replace(base_p, exit="ema", ladder=LADDER_LOOSE, trail_r=1.0),
        "P5 pullback + target3R loose": replace(base_p, target_r=3, ladder=LADDER_LOOSE, trail_r=1.0),
        "P6 pullback + trail only loose": replace(base_p, exit="trail", ladder=LADDER_LOOSE, trail_r=1.0),
        "P7 P5 + NIFTY trend": replace(base_p, target_r=3, ladder=LADDER_LOOSE, trail_r=1.0, market="trend"),
        "P8 P5 + NIFTY same": replace(base_p, target_r=3, ladder=LADDER_LOOSE, trail_r=1.0, market="same"),
        "P9 P5 + gap<=5": replace(base_p, target_r=3, ladder=LADDER_LOOSE, trail_r=1.0, max_gap_pct=5),
        "B0 both + vol1.2 gap<=5": TP(mode="both", vol_mult=1.2, max_gap_pct=5),
        "B1 B0 + target3R loose": TP(mode="both", vol_mult=1.2, max_gap_pct=5, target_r=3, ladder=LADDER_LOOSE, trail_r=1.0),
        "B2 B1 + NIFTY trend": TP(mode="both", vol_mult=1.2, max_gap_pct=5, target_r=3, ladder=LADDER_LOOSE, trail_r=1.0, market="trend"),
    }
    return v


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--charts", metavar="CODE", help="save charts for variant with this code, e.g. P5")
    a = ap.parse_args()
    D = load()
    days = sorted(D["nifty"])
    print(f"Days {days[0]} → {days[-1]} ({len(days)})\n")
    print(f"{'variant':38} {'trades':>6} {'win%':>5} {'SL':>3} {'net ₹':>8} {'maxDD':>7} {'1st half':>8} {'2nd half':>8}")
    for name, p in variants().items():
        tr = run_all(D, p)
        st = stats(tr, days)
        print(f"{name:38} {st['n']:6} {100 * st['win'] // max(st['n'], 1):5} {st['sl']:3} "
              f"{st['net']:+8.0f} {st['dd']:+7.0f} {st['h1']:+8.0f} {st['h2']:+8.0f}", flush=True)
        if a.charts and name.split()[0] == a.charts:
            d = os.path.join(OUT, f"trend_{a.charts}")
            os.makedirs(d, exist_ok=True)
            for t in tr:
                bars = D["bars"][t.token][t.day]
                plot_trade(t, bars, D["vw"][t.token][t.day],
                           os.path.join(d, f"{'win' if t.net > 0 else 'loss'}_{t.day}_{t.symbol.replace('&', '')}.png"))
            for t in sorted(tr, key=lambda t: t.entry_t):
                print(f"    {t.day} {t.symbol:12} {t.side:5} {getattr(t, 'kind', ''):8} {t.entry_t:%H:%M} "
                      f"{t.reason:10} ₹{t.net:+6.0f}")


if __name__ == "__main__":
    main()
