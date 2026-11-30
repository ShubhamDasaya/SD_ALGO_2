"""
===============================================================================
STOCK INTRADAY LAB — VWAP Retest + ORB + PDH/PDL  (5-min, no partial exit)
===============================================================================
  python -m backtest.stock_lab                  # default params summary
  python -m backtest.stock_lab --charts         # save PNG charts per trade
  python -m backtest.stock_lab --grid           # parameter grid search

Setup (LONG — stock comes from TOP GAINERS):
  1. Stock gap-up between min_gap_pct and max_gap_pct, RVOL >= min_rvol  (09:31 scan)
  2. ORB = first 15 min (09:15–09:30)
  3. Market: if NIFTY is more than mkt_band % up/down, only that side is traded
  4. VWAP trend filter: >= vwap_trend share of 5m closes ABOVE VWAP before signal
  5. Signal: a 5m candle whose LOW comes within vwap_pct_tol of VWAP (retest),
             closes ABOVE VWAP, body >= body_min × range, close in top part of range
  6. Volume: signal bar volume >= vol_mult × mean of prev-10 5m bars
  7. Entry: signal bar close
  8. SL: min(candle_low, VWAP), bounded to [min_sl_pct, max_sl_pct] of price
  9. Target: nearest of [ORB-High, PDH, 2R] that is >= min_rr × risk away
 10. Exit: ladder trail (no partial), force close at squareoff

SHORT (TOP LOSERS) = exact mirror with ORB-Low and PDL.

No partial booking — full position in, full position out — to minimise charges.
Ladder trail: (trigger_R → lock_R) same as the option buy engine.
===============================================================================
"""
from __future__ import annotations

import argparse
import glob
import itertools
import json
import os
import pickle
import statistics
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Dict, List, Optional, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

from strategy.stock_intraday import equity_charges

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "docs", "charts")


# ═══════════════════════════════════ PARAMS ═══════════════════════════════════

@dataclass
class SP:
    # ---- scan
    picks_per_side: int = 5         # top N gainers / losers
    min_rvol: float = 1.5           # relative volume vs 10-day avg (at scan time)
    min_gap_pct: float = 0.3        # min gap vs prev close to qualify
    max_gap_pct: float = 5.0        # bigger gaps snap back — entry is far from VWAP, not a retest
    # ---- market filter: |NIFTY % vs prev close| > band → trade only that side
    market: str = "trend"           # off | same | trend
    mkt_band: float = 0.3
    # ---- signal
    vwap_trend: float = 0.45        # min share of 5m closes on correct side of VWAP
    vwap_pct_tol: float = 0.015     # price-relative tolerance: low <= vw*(1+tol) for LONG
    body_min: float = 0.60          # signal candle body / range
    pos_in_min: float = 0.60        # (close−low)/range for LONG (inverse for SHORT)
    vol_mult: float = 1.2           # signal bar vol >= vol_mult × mean of prev bars
    # ---- RR / sizing
    min_rr: float = 1.5             # target must be >= min_rr × risk
    risk_inr: float = 300.0         # max ₹ risk per trade
    capital: float = 15000.0        # MIS capital bucket
    leverage: float = 5.0           # MIS leverage multiplier
    min_sl_pct: float = 0.3         # SL distance floor as % of price
    max_sl_pct: float = 1.5         # SL distance ceiling (wider for gap-up stocks)
    # ---- time window
    start: time = time(9, 30)       # earliest signal bar close time
    end: time = time(11, 0)         # latest signal bar close time
    squareoff: time = time(14, 45)
    # ---- exit: ladder trail, no partial
    ladder: tuple = ((0.5, -0.5), (1.0, 0.0), (2.0, 1.0), (4.0, 3.5))
    trail_r: float = 0.5            # trail: peak − trail_r × risk (after last step)


# ═══════════════════════════════════ HELPERS ══════════════════════════════════

def _to_5m(bars_1m: List[Dict]) -> List[Dict]:
    """Aggregate 1-min bars into 5-min bars (same logic as ReplayConn._to_5m)."""
    out: Dict[datetime, Dict] = {}
    for b in bars_1m:
        k = b["timestamp"].replace(minute=b["timestamp"].minute // 5 * 5, second=0)
        o = out.get(k)
        if not o:
            out[k] = dict(b, timestamp=k)
        else:
            o["high"] = max(o["high"], b["high"])
            o["low"] = min(o["low"], b["low"])
            o["close"] = b["close"]
            o["volume"] = o.get("volume", 0) + b.get("volume", 0)
    return sorted(out.values(), key=lambda b: b["timestamp"])


def _vwap(bars: List[Dict]) -> Dict[datetime, float]:
    """Cumulative session VWAP from 5-min bars → {bar_open_ts: vwap}."""
    pv = vv = 0.0
    out: Dict[datetime, float] = {}
    for b in bars:
        tp = (b["high"] + b["low"] + b["close"]) / 3
        pv += tp * max(b["volume"], 1)
        vv += max(b["volume"], 1)
        out[b["timestamp"]] = pv / vv
    return out


def _orb(bars: List[Dict], session: datetime) -> Tuple[float, float]:
    """High / low of bars in [session, session+15min)."""
    end_ts = session + timedelta(minutes=15)
    ob = [b for b in bars if session <= b["timestamp"] < end_ts]
    if not ob:
        return 0.0, 0.0
    return max(b["high"] for b in ob), min(b["low"] for b in ob)


def _trail_sl(entry: float, risk: float, peak: float,
              is_long: bool, ladder: tuple, trail_r: float) -> float:
    """Compute trailing SL from ladder. Pure — caller ensures it only tightens."""
    sign = 1 if is_long else -1
    gain_r = (peak - entry) * sign / risk
    best_lock = -1.0
    last_trig = ladder[-1][0] if ladder else 0.0
    for trig, lock in sorted(ladder):
        if gain_r >= trig:
            best_lock = lock
    lock_sl = entry + sign * best_lock * risk
    if gain_r > last_trig:
        trail = peak - sign * trail_r * risk
        return round(max(trail, lock_sl) if is_long else min(trail, lock_sl), 2)
    return round(lock_sl, 2)


def _bound_sl(entry: float, raw_sl: float, is_long: bool,
              min_pct: float, max_pct: float) -> Tuple[float, float]:
    """Clamp SL distance to [min_pct, max_pct]% of entry price."""
    dist = abs(entry - raw_sl)
    dist = min(max(dist, entry * min_pct / 100), entry * max_pct / 100)
    sl = round(entry - dist if is_long else entry + dist, 2)
    return sl, round(dist, 2)


def _market_ok(nifty: Optional[Dict[datetime, float]], ts: datetime,
               is_long: bool, p: "SP") -> bool:
    if p.market == "off" or not nifty or ts not in nifty:
        return True
    n = nifty[ts]
    if p.market == "same":
        return n > 0 if is_long else n < 0
    if abs(n) <= p.mkt_band:
        return True
    return n > 0 if is_long else n < 0


# ══════════════════════════════════ SCANNER ═══════════════════════════════════

def scan_day(daily: Dict[str, List], five: Dict[str, List],
             day: date, p: SP) -> List[Dict]:
    """
    Simulate the 09:31 scan: top gainers + losers with RVOL filter.
    Returns list of dicts with token, side, pdh, pdl, rvol.
    """
    session = datetime.combine(day, time(9, 15))
    rows = []
    for tok, hist_daily in daily.items():
        prev = [b for b in hist_daily if b["timestamp"].date() < day]
        if len(prev) < 10:
            continue
        y = prev[-1]
        # First 5-min bar of today as "current price"
        today5 = [b for b in (five.get(tok) or []) if b["timestamp"].date() == day]
        if not today5:
            continue
        first_bar = min(today5, key=lambda b: b["timestamp"])
        pct = (first_bar["open"] - y["close"]) / y["close"] * 100
        if not (p.min_gap_pct <= abs(pct) <= p.max_gap_pct):
            continue
        # RVOL: sum of first-15-min volume vs 10d avg
        early_vol = sum(b["volume"] for b in today5
                        if b["timestamp"] < session + timedelta(minutes=20))
        avg_daily = statistics.mean(b["volume"] for b in prev[-10:])
        rvol = round(early_vol / max(avg_daily * 0.10, 1), 2)   # ~10% of day vol in first 15 min
        if rvol < p.min_rvol:
            continue
        rows.append({"token": tok, "pct": pct, "rvol": rvol,
                     "pdh": y["high"], "pdl": y["low"]})

    gainers = sorted([r for r in rows if r["pct"] > 0],
                     key=lambda r: (-r["pct"]))[:p.picks_per_side]
    losers = sorted([r for r in rows if r["pct"] < 0],
                    key=lambda r: r["pct"])[:p.picks_per_side]
    result = []
    for r in gainers:
        result.append({**r, "side": "LONG"})
    for r in losers:
        result.append({**r, "side": "SHORT"})
    return result


# ═══════════════════════════════ TRADE OBJECT ═════════════════════════════════

@dataclass
class StockTrade:
    day: date
    symbol: str
    token: str
    side: str
    entry_t: datetime
    exit_t: datetime = None
    entry: float = 0.0
    exit_price: float = 0.0
    sl: float = 0.0
    risk: float = 0.0
    target: Optional[float] = None
    qty: int = 0
    reason: str = ""
    peak: float = 0.0
    gross: float = 0.0
    charges: float = 0.0
    # chart helpers
    sl_history: List[Tuple[datetime, float]] = field(default_factory=list)
    orb_h: float = 0.0
    orb_l: float = 0.0
    pdh: float = 0.0
    pdl: float = 0.0

    @property
    def net(self) -> float:
        return round(self.gross - self.charges, 2)


# ══════════════════════════════════ STRATEGY ══════════════════════════════════

def run_stock(tok: str, sym: str,
              bars5: List[Dict], daily_bars: List[Dict],
              day: date, side: str,
              pdh: float, pdl: float, p: SP,
              nifty: Optional[Dict[datetime, float]] = None) -> Optional[StockTrade]:
    """
    Run the VWAP-Retest strategy on one stock/day.
    nifty: {5m bar ts: NIFTY % vs prev close} for the market filter (None → filter off).
    Returns a StockTrade if entered, else None.
    """
    session = datetime.combine(day, time(9, 15))
    today = sorted([b for b in bars5 if b["timestamp"].date() == day],
                   key=lambda b: b["timestamp"])
    if len(today) < 6:
        return None

    vw_map = _vwap(today)
    orb_h, orb_l = _orb(today, session)
    if orb_h <= orb_l:
        return None

    is_long = side == "LONG"
    sign = 1 if is_long else -1

    vw_above = vw_total = 0
    vol_window: List[float] = []
    signal_idx: Optional[int] = None
    sig_bar = sig_vw = None

    for i, bar in enumerate(today):
        bar_end_t = (bar["timestamp"] + timedelta(minutes=5)).time()
        vw = vw_map.get(bar["timestamp"])
        if not vw:
            continue

        # Running VWAP-side tally
        vw_total += 1
        if bar["close"] > vw:
            vw_above += 1

        # Volume window (keep last 10)
        if bar["volume"] > 0:
            vol_window.append(bar["volume"])
        if len(vol_window) > 11:
            vol_window.pop(0)

        # Only look for signal inside the allowed window
        if bar_end_t < p.start or bar_end_t > p.end:
            continue
        if vw_total < 4:
            continue
        if not _market_ok(nifty, bar["timestamp"], is_long, p):
            continue

        # ── VWAP trend filter ───────────────────────────────────────────────
        share = (vw_above / vw_total) if is_long else ((vw_total - vw_above) / vw_total)
        if share < p.vwap_trend:
            continue

        # ── Retest: candle must touch VWAP ─────────────────────────────────
        rng = bar["high"] - bar["low"]
        if rng < bar["close"] * 0.0005:   # too tight, skip
            continue
        body = abs(bar["close"] - bar["open"]) / rng
        pos = (bar["close"] - bar["low"]) / rng

        # price-relative touch: bar must have LOW within vwap_pct_tol of VWAP
        touch_vwap = (bar["low"] <= vw * (1 + p.vwap_pct_tol)) if is_long \
                else (bar["high"] >= vw * (1 - p.vwap_pct_tol))
        strong_close = (bar["close"] > vw and bar["close"] > bar["open"]) if is_long \
                  else (bar["close"] < vw and bar["close"] < bar["open"])
        good_shape = body >= p.body_min and (
            pos >= p.pos_in_min if is_long else (1 - pos) >= p.pos_in_min)

        if not (touch_vwap and strong_close and good_shape):
            continue

        # ── Volume confirmation ─────────────────────────────────────────────
        prev_vols = vol_window[:-1]  # exclude current bar
        avg_vol = statistics.mean(prev_vols) if prev_vols else 0.0
        if avg_vol <= 0 or bar["volume"] < p.vol_mult * avg_vol:
            continue

        # ── Signal found ────────────────────────────────────────────────────
        signal_idx, sig_bar, sig_vw = i, bar, vw
        break

    if signal_idx is None:
        return None

    # ── Entry price & SL ───────────────────────────────────────────────────
    entry = sig_bar["close"]
    raw_sl = (min(sig_bar["low"], sig_vw) if is_long
              else max(sig_bar["high"], sig_vw))
    sl_price, risk = _bound_sl(entry, raw_sl, is_long, p.min_sl_pct, p.max_sl_pct)
    if risk < 0.05:
        return None

    # ── Target: nearest qualifying level (with 2R fallback) ───────────────
    rr_target = round(entry + sign * 2.0 * risk, 2)   # always a valid 2R target
    if is_long:
        cands = [lv for lv in [orb_h, pdh, rr_target]
                 if lv and (lv - entry) >= p.min_rr * risk]
    else:
        cands = [lv for lv in [orb_l, pdl, rr_target]
                 if lv and (entry - lv) >= p.min_rr * risk]
    if not cands:
        return None
    target = min(cands, key=lambda lv: abs(lv - entry))

    # ── Position size ──────────────────────────────────────────────────────
    by_risk = int(p.risk_inr // max(risk, 0.01))
    by_cap = int((p.capital * p.leverage) // max(entry, 0.01))
    qty = max(min(by_risk, by_cap, 1000), 0)
    if qty <= 0:
        return None

    entry_t = sig_bar["timestamp"] + timedelta(minutes=5)   # entry at next bar open
    trade = StockTrade(
        day=day, symbol=sym, token=tok, side=side,
        entry_t=entry_t, entry=entry,
        sl=sl_price, risk=risk, target=target, qty=qty, peak=entry,
        orb_h=orb_h, orb_l=orb_l, pdh=pdh, pdl=pdl,
    )
    trade.sl_history.append((entry_t, sl_price))

    # ── Simulate forward from entry ────────────────────────────────────────
    # Intrabar order is unknown, so the SL from previous bars is checked before
    # this bar's high/low is allowed to move the trail.
    for bar in today[signal_idx + 1:]:
        bar_t = bar["timestamp"] + timedelta(minutes=5)

        hit_sl = bar["low"] <= trade.sl if is_long else bar["high"] >= trade.sl
        if hit_sl:
            trade.exit_t = bar_t
            trade.exit_price = (min(trade.sl, bar["open"]) if is_long
                                else max(trade.sl, bar["open"]))   # gap through SL
            locked = (trade.sl - entry) * sign
            trade.reason = "TRAIL_EXIT" if locked > 0.01 * risk else "STOP_LOSS"
            break

        if (is_long and bar["high"] >= target) or (not is_long and bar["low"] <= target):
            trade.exit_t, trade.exit_price, trade.reason = bar_t, target, "TARGET"
            break

        if bar_t.time() >= p.squareoff:
            trade.exit_t, trade.exit_price, trade.reason = bar_t, bar["close"], "EOD"
            break

        trade.peak = (max(trade.peak, bar["high"]) if is_long
                      else min(trade.peak, bar["low"]))
        new_sl = _trail_sl(entry, risk, trade.peak, is_long, p.ladder, p.trail_r)
        trade.sl = (max(trade.sl, new_sl) if is_long else min(trade.sl, new_sl))
        trade.sl_history.append((bar_t, trade.sl))

    if trade.exit_t is None:
        return None   # incomplete data, skip

    gross = (trade.exit_price - entry) * qty * sign
    chg = equity_charges(qty, entry, trade.exit_price)
    trade.gross = round(gross, 2)
    trade.charges = round(chg, 2)
    return trade


# ═══════════════════════════════════ CHART ════════════════════════════════════

def plot_trade(trade: StockTrade, bars5: List[Dict],
               vw_map: Dict[datetime, float], path: str) -> str:
    """
    Two-panel chart:
      Top  (3/4): candles + VWAP + ORB box + PDH/PDL + entry ▲/▼ + trail SL + exit ✕
      Bottom (1/4): volume bars (signal bar in orange) + avg line
    """
    day = trade.day
    today = sorted([b for b in bars5 if b["timestamp"].date() == day],
                   key=lambda b: b["timestamp"])
    if not today:
        return path

    fig, (ax1, ax2) = plt.subplots(
        2, 1, figsize=(17, 9),
        gridspec_kw={"height_ratios": [3, 1]},
        sharex=True
    )
    fig.patch.set_facecolor("#0f172a")
    for ax in (ax1, ax2):
        ax.set_facecolor("#1e293b")
        ax.tick_params(colors="#94a3b8", labelsize=8)
        for spine in ax.spines.values():
            spine.set_edgecolor("#334155")

    n = len(today)
    idx_map = {b["timestamp"]: i for i, b in enumerate(today)}

    def xi(ts: datetime) -> int:
        # find nearest 5-min bucket
        k = ts.replace(second=0, microsecond=0)
        # check exact match first
        if k in idx_map:
            return idx_map[k]
        # find closest
        best = min(idx_map.items(), key=lambda kv: abs((kv[0] - k).total_seconds()))
        return best[1]

    avg_vol = statistics.mean(b["volume"] for b in today if b["volume"] > 0) or 1
    sig_entry_i = xi(trade.entry_t - timedelta(minutes=5))   # signal bar index

    # ── Candlesticks ──────────────────────────────────────────────────────
    for i, b in enumerate(today):
        col = "#22c55e" if b["close"] >= b["open"] else "#ef4444"
        ax1.plot([i, i], [b["low"], b["high"]], color=col, lw=0.8, alpha=0.8)
        bh = max(abs(b["close"] - b["open"]), b["high"] * 0.0003)
        ax1.add_patch(Rectangle(
            (i - 0.37, min(b["open"], b["close"])), 0.74, bh,
            color=col, zorder=2
        ))
        # Volume bars
        vcol = ("#f97316" if i == sig_entry_i        # signal bar → orange
                else ("#22c55e" if b["close"] >= b["open"] else "#ef4444"))
        ax2.bar(i, b["volume"], color=vcol, alpha=0.7, width=0.72)

    # ── Avg volume lines ──────────────────────────────────────────────────
    ax2.axhline(avg_vol, color="#94a3b8", lw=0.8, ls="--", label="Avg vol", alpha=0.8)
    ax2.axhline(avg_vol * 1.5, color="#f59e0b", lw=0.8, ls=":", label="1.5× avg", alpha=0.9)

    # ── ORB box ───────────────────────────────────────────────────────────
    orb_end_i = xi(datetime.combine(day, time(9, 29)))
    ax1.add_patch(Rectangle(
        (0, trade.orb_l), orb_end_i + 0.6, trade.orb_h - trade.orb_l,
        color="#3b82f6", alpha=0.08, zorder=1
    ))
    ax1.axhline(trade.orb_h, color="#60a5fa", lw=0.9, ls="--", alpha=0.7)
    ax1.axhline(trade.orb_l, color="#60a5fa", lw=0.9, ls="--", alpha=0.7)
    ax1.text(n - 1, trade.orb_h, " ORB H", color="#60a5fa", va="bottom", fontsize=8)
    ax1.text(n - 1, trade.orb_l, " ORB L", color="#60a5fa", va="top", fontsize=8)

    # ── VWAP line ─────────────────────────────────────────────────────────
    vw_pts = sorted([(idx_map[ts], v) for ts, v in vw_map.items() if ts in idx_map])
    if vw_pts:
        ax1.plot([x for x, _ in vw_pts], [v for _, v in vw_pts],
                 color="#fbbf24", lw=1.8, label="VWAP", zorder=4, alpha=0.9)

    # ── PDH / PDL ─────────────────────────────────────────────────────────
    if trade.pdh:
        ax1.axhline(trade.pdh, color="#f87171", lw=0.9, ls=":", alpha=0.8)
        ax1.text(0, trade.pdh, "PDH", color="#f87171", fontsize=8, va="bottom")
    if trade.pdl:
        ax1.axhline(trade.pdl, color="#4ade80", lw=0.9, ls=":", alpha=0.8)
        ax1.text(0, trade.pdl, "PDL", color="#4ade80", fontsize=8, va="top")

    # ── Target line ───────────────────────────────────────────────────────
    if trade.target:
        ax1.axhline(trade.target, color="#38bdf8", lw=1.0, ls="--", alpha=0.8)
        ax1.text(n - 1, trade.target, " Target", color="#38bdf8", va="bottom", fontsize=8)

    # ── Trailing SL path ─────────────────────────────────────────────────
    if trade.sl_history:
        sl_xs = [xi(t) for t, _ in trade.sl_history]
        sl_ys = [s for _, s in trade.sl_history]
        ax1.step(sl_xs, sl_ys, color="#c084fc", lw=1.3, ls="-.", where="post",
                 label="Trail SL", zorder=5, alpha=0.9)

    # ── Entry ▲/▼ marker ─────────────────────────────────────────────────
    ei = xi(trade.entry_t)
    up = trade.side == "LONG"
    ax1.scatter(ei, trade.entry,
                marker="^" if up else "v", s=200,
                color="#818cf8", zorder=7, label=f"Entry {trade.entry:.2f}")

    # ── Exit ✕ marker ─────────────────────────────────────────────────────
    if trade.exit_t:
        ei2 = xi(trade.exit_t)
        ax1.scatter(ei2, trade.exit_price,
                    marker="x", s=180, color="#f8fafc", zorder=7,
                    label=f"Exit {trade.exit_price:.2f} ({trade.reason})")
        ax1.plot([ei, ei2], [trade.entry, trade.entry],
                 color="#475569", lw=0.7, ls=":", zorder=3)

    # ── Titles / labels ───────────────────────────────────────────────────
    net_color = "#4ade80" if trade.net >= 0 else "#f87171"
    ax1.set_title(
        f"{trade.symbol}  |  {day:%d-%b-%Y %a}  |  {trade.side}  {trade.qty} shares  |  "
        f"{trade.entry_t:%H:%M} → {trade.exit_t:%H:%M}  |  {trade.reason}  |  "
        f"net ₹{trade.net:+,.0f}  (gross ₹{trade.gross:+,.0f}  charges ₹{trade.charges:.0f})",
        fontsize=10, color=net_color, pad=8
    )
    ax1.legend(loc="upper left", fontsize=8,
               facecolor="#1e293b", edgecolor="#334155", labelcolor="#e2e8f0")
    ax1.grid(alpha=0.10, color="#334155")
    ax2.legend(loc="upper right", fontsize=7,
               facecolor="#1e293b", edgecolor="#334155", labelcolor="#e2e8f0")
    ax2.grid(alpha=0.08, color="#334155")
    ax2.set_ylabel("Volume", color="#94a3b8", fontsize=8)

    ticks = list(range(0, n, max(n // 12, 1)))
    ax2.set_xticks(ticks)
    ax2.set_xticklabels(
        [today[i]["timestamp"].strftime("%H:%M") for i in ticks],
        fontsize=8, color="#94a3b8"
    )
    fig.tight_layout(h_pad=0.6)
    os.makedirs(os.path.dirname(path) if os.path.dirname(path) else ".", exist_ok=True)
    fig.savefig(path, dpi=100, facecolor=fig.get_facecolor())
    plt.close(fig)
    return path


# ═══════════════════════════════════ RUNNER ═══════════════════════════════════

def run_all(five: Dict[str, List], daily: Dict[str, List],
            names: Dict[str, str], p: SP,
            save_charts: bool = False,
            nifty: Optional[Dict[date, Dict[datetime, float]]] = None) -> List[StockTrade]:
    """Run strategy on all tokens, all available days."""
    days = sorted({b["timestamp"].date()
                   for bars in five.values() for b in bars[::6]})
    all_trades: List[StockTrade] = []

    for day in days:
        picks = scan_day(daily, five, day, p)
        for pick in picks:
            tok = pick["token"]
            if tok not in five:
                continue
            sym = names.get(tok, tok[:6])
            tr = run_stock(tok, sym, five[tok], daily.get(tok, []),
                           day, pick["side"], pick["pdh"], pick["pdl"], p,
                           nifty=(nifty or {}).get(day))
            if tr is None:
                continue
            all_trades.append(tr)

            if save_charts:
                today_b = [b for b in five[tok] if b["timestamp"].date() == day]
                vw_map = _vwap(today_b)
                tag = "win" if tr.net >= 0 else "loss"
                path_out = os.path.join(OUT, f"stock_{tag}_{day}_{sym[:8].replace(' ', '_')}.png")
                plot_trade(tr, five[tok], vw_map, path_out)
                print(f"  chart: {os.path.basename(path_out)}  net ₹{tr.net:+,.0f}", flush=True)

    return all_trades


def print_summary(trades: List[StockTrade], label: str = ""):
    if not trades:
        print(f"\n  {label}  — no trades.")
        return
    total = sum(t.net for t in trades)
    wins = [t for t in trades if t.net > 0]
    losses = [t for t in trades if t.net <= 0]
    days_active = len({t.day for t in trades})
    print(f"\n{'─'*65}")
    print(f"  {label}")
    print(f"  Trades : {len(trades)}  on  {days_active} days")
    print(f"  Net    : ₹{total:+,.0f}  (avg ₹{total/len(trades):+,.0f}/trade)")
    print(f"  Win %  : {100*len(wins)//max(len(trades),1)}%  "
          f"({len(wins)} wins / {len(losses)} losses)")
    if wins:
        print(f"  Avg W  : ₹{statistics.mean(t.net for t in wins):+,.0f}  "
              f"Avg L  : ₹{statistics.mean(t.net for t in losses):+,.0f}" if losses else "")
    by_reason: Dict[str, List[float]] = {}
    for t in trades:
        by_reason.setdefault(t.reason, []).append(t.net)
    for r, nets in sorted(by_reason.items()):
        print(f"    {r:17} {len(nets):3} trades  ₹{sum(nets):+,.0f}  "
              f"win {sum(1 for x in nets if x > 0)}/{len(nets)}")
    # Consecutive losses
    streak = max_streak = 0
    for t in sorted(trades, key=lambda t: t.entry_t):
        if t.net < 0:
            streak += 1
            max_streak = max(max_streak, streak)
        else:
            streak = 0
    print(f"  Max cons. losses: {max_streak}")


# ═══════════════════════════════════ MAIN ═════════════════════════════════════

def _load_data() -> Tuple[Dict, Dict, Dict]:
    """Returns (five, daily, names). Loads from replay_cache_1m_*.pkl."""
    cache_files = sorted(glob.glob("data/replay_cache_1m_*.pkl"), key=os.path.getmtime)
    if not cache_files:
        raise FileNotFoundError(
            "No data/replay_cache_1m_*.pkl found. Run replay_paper.py first."
        )
    path = cache_files[-1]
    print(f"Loading {os.path.basename(path)} ...")
    daily_raw, five_raw = pickle.load(open(path, "rb"))

    # Build name map: token -> NSE symbol (scrip master cached by instruments.py)
    names = {tok: tok[:6] for tok in five_raw}
    if os.path.exists("scrip_master_cache.json"):
        for item in json.load(open("scrip_master_cache.json")):
            if item.get("exch_seg") == "NSE" and item.get("token") in names \
                    and item.get("symbol", "").endswith("-EQ"):
                names[item["token"]] = item["symbol"][:-3]

    # Normalise bar format: some caches use "t"/"o"/"h"/"l"/"c"/"v" short keys
    def _norm(bars):
        if not bars:
            return bars
        if "o" in bars[0]:
            return [{"timestamp": b["t"], "open": b["o"], "high": b["h"],
                     "low": b["l"], "close": b["c"], "volume": b.get("v", 0)}
                    for b in bars]
        return bars

    # The replay cache stores 1-min bars in 'five'; aggregate to 5-min here.
    five_raw = {tok: _to_5m(_norm(bars)) for tok, bars in five_raw.items()}
    daily_raw = {tok: _norm(bars) for tok, bars in daily_raw.items()}

    # Count stocks with actual data
    with_data = sum(1 for bars in five_raw.values() if bars)
    total = len(five_raw)
    if with_data == 0:
        print(
            f"\n⚠  Replay cache has {total} tokens but all are empty.\n"
            "   Run  python replay_paper.py --days 21  while connected to Angel One\n"
            "   to populate data/replay_cache_1m_*.pkl with real stock bars.\n"
            "   Then re-run this lab.\n"
        )
    else:
        print(f"  Stocks with 5-min data: {with_data}/{total}")

    return five_raw, daily_raw, names


def _load_nifty(path: str = "data/bt_cache.pkl") -> Dict[date, Dict[datetime, float]]:
    """{day: {5m bar ts: NIFTY % vs prev close}} from the option-bot cache."""
    if not os.path.exists(path):
        print("  ⚠ no NIFTY cache — market filter off")
        return {}
    n5 = _to_5m(pickle.load(open(path, "rb"))["nifty_1m"])
    out: Dict[date, Dict[datetime, float]] = {}
    prev_close = None
    for d in sorted({b["timestamp"].date() for b in n5}):
        bars = [b for b in n5 if b["timestamp"].date() == d]
        if prev_close:
            out[d] = {b["timestamp"]: (b["close"] - prev_close) / prev_close * 100 for b in bars}
        prev_close = bars[-1]["close"]
    return out


def main():
    parser = argparse.ArgumentParser(description="Stock VWAP-Retest backtest")
    parser.add_argument("--charts", action="store_true",
                        help="Save a PNG chart for every trade")
    parser.add_argument("--grid", action="store_true",
                        help="Parameter grid search (saves data/stock_lab.pkl)")
    parser.add_argument("--top-charts", type=int, default=0, metavar="N",
                        help="Save charts for top N wins + N losses only")
    args = parser.parse_args()

    five, daily, names = _load_data()
    nifty = _load_nifty()

    if args.grid:
        print("Grid search …")
        rows = []
        grid = itertools.product(
            [0.45, 0.50, 0.60],        # vwap_trend
            [0.008, 0.010, 0.015],     # vwap_pct_tol
            [0.45, 0.50, 0.60],        # body_min
            [0.6, 0.8, 1.0],           # vol_mult
            [0.8, 1.0, 1.5],           # min_rr
            [time(9, 30), time(10, 0)],  # start
        )
        for vt, tol, bm, vm, rr, st in grid:
            pp = SP(vwap_trend=vt, vwap_pct_tol=tol, body_min=bm, vol_mult=vm,
                    min_rr=rr, start=st)
            trades = run_all(five, daily, names, pp, nifty=nifty)
            net = sum(t.net for t in trades)
            win = sum(1 for t in trades if t.net > 0)
            label = (f"vt{vt} tol{tol} bm{bm} vm{vm} rr{rr} {st:%H:%M}")
            rows.append((label, len(trades), round(net), round(100 * win / max(len(trades), 1))))
            print(rows[-1], flush=True)
        pickle.dump(rows, open("data/stock_lab.pkl", "wb"))
        rows.sort(key=lambda r: -r[2])
        print("\n── Top 10 by net ──")
        for r in rows[:10]:
            print(f"  {r[0]}  trades={r[1]}  net=₹{r[2]:+,}  win={r[3]}%")
        return

    p = SP()
    trades = run_all(five, daily, names, p, save_charts=args.charts, nifty=nifty)
    print_summary(trades, label="VWAP Retest  (default params)")

    if args.top_charts and not args.charts:
        ranked = sorted(trades, key=lambda t: t.net)
        n = args.top_charts
        targets = ranked[:n] + ranked[-n:]
        print(f"\nSaving top-{n} charts …")
        for t in targets:
            today_b = [b for b in five.get(t.token, []) if b["timestamp"].date() == t.day]
            vw_map = _vwap(today_b)
            tag = "win" if t.net >= 0 else "loss"
            sym = t.symbol.replace(" ", "_")[:8]
            path_out = os.path.join(OUT, f"stock_{tag}_{t.day}_{sym}.png")
            plot_trade(t, five.get(t.token, []), vw_map, path_out)
            print(f"  {os.path.basename(path_out)}  net ₹{t.net:+,.0f}", flush=True)


if __name__ == "__main__":
    main()
