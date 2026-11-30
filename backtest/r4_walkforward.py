"""
===============================================================================
R4 WALK-FORWARD — 2 years, realistic costs  (data: backtest/fetch_stock_2y.py)
===============================================================================
  python -m backtest.r4_walkforward                 # both scenarios, writes docs/R4_2Y_WALKFORWARD.md
  python -m backtest.r4_walkforward --no-doc        # print only

Strategy = backtest/stock_lab.py run_stock() with its SP defaults (R4), unchanged,
except: square-off 14:55, risk per scenario, notional cap = capital × leverage / 3.
Added here (live-parity / realism):
  * liquidity: first 5m open ₹100–5,000 and 10-day avg daily turnover >= ₹20 Cr
  * max 3 trades/day (first 3 entries by time)
  * equity_charges() on every trade on slipped prices + 0.05% slippage per side
  * IS = first 18 months, OOS = last 6 months (parameters are NOT re-fit)
===============================================================================
"""
from __future__ import annotations

import argparse
import glob
import os
import statistics
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from typing import Dict, List

import numpy as np

from backtest.fetch_stock_2y import CACHE_DIR, EPOCH
from backtest.stock_lab import SP, _load_nifty, run_stock
from strategy.stock_intraday import equity_charges

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NIFTY_PKL = os.path.join(ROOT, "data", "bt_long_20241125_20261127.pkl")
DOC = os.path.join(ROOT, "docs", "R4_2Y_WALKFORWARD.md")
START, END = date(2024, 11, 25), date(2026, 11, 27)
OOS_START = date(2026, 5, 25)          # last 6 months
R4_TUNED_FROM = date(2026, 10, 29)     # R4 filters were chosen on 29-Oct → 27-Nov-2026 data
SLIP = 0.0005                          # 0.05% per side
MAX_TRADES_DAY = 3
MIN_PX, MAX_PX, MIN_TURNOVER_CR = 100.0, 5000.0, 20.0
FIRST4_END_MIN = 9 * 60 + 35           # bars starting before 09:35 = first 20 min (as scan_day)


def _day_of(m) -> np.ndarray:
    return m // 1440


class Stock:
    def __init__(self, z):
        self.token, self.name = str(z["token"]), str(z["name"])
        self.ts, self.o, self.h, self.l, self.c, self.v = (z["f_ts"], z["f_o"], z["f_h"], z["f_l"], z["f_c"], z["f_v"])
        days, idx = np.unique(_day_of(self.ts), return_index=True)
        ends = list(idx[1:]) + [len(self.ts)]
        self.span = {int(d): (int(s), int(e)) for d, s, e in zip(days, idx, ends)}
        self.dday = _day_of(z["d_ts"])
        self.dh, self.dl, self.dc, self.dv = z["d_h"], z["d_l"], z["d_c"], z["d_v"]

    def bars(self, day: int) -> List[dict]:
        s, e = self.span[day]
        return [{"timestamp": EPOCH + timedelta(minutes=int(self.ts[i])), "open": float(self.o[i]),
                 "high": float(self.h[i]), "low": float(self.l[i]), "close": float(self.c[i]),
                 "volume": float(self.v[i])} for i in range(s, e)]


def load_stocks() -> List[Stock]:
    files = sorted(f for f in glob.glob(os.path.join(CACHE_DIR, "*.npz")) if ".tmp." not in f)
    return [Stock(np.load(f)) for f in files]


def scan(stocks: List[Stock], day: int, p: SP) -> List[dict]:
    """stock_lab.scan_day rules + live liquidity filters, on arrays (no look-ahead)."""
    rows = []
    for s in stocks:
        if day not in s.span:
            continue
        k = int(np.searchsorted(s.dday, day))          # daily rows strictly before today
        if k < 10:
            continue
        pc = float(s.dc[k - 1])
        st, en = s.span[day]
        first_open = float(s.o[st])
        if not (MIN_PX <= first_open <= MAX_PX):
            continue
        turnover_cr = float(np.mean(s.dv[k - 10:k] * s.dc[k - 10:k])) / 1e7
        if turnover_cr < MIN_TURNOVER_CR:
            continue
        pct = (first_open - pc) / pc * 100
        if not (p.min_gap_pct <= abs(pct) <= p.max_gap_pct):
            continue
        tod = s.ts[st:en] % 1440
        vol4 = float(s.v[st:en][tod < FIRST4_END_MIN].sum())
        rvol = round(vol4 / max(float(np.mean(s.dv[k - 10:k])) * 0.10, 1), 2)
        if rvol < p.min_rvol:
            continue
        rows.append({"s": s, "pct": pct, "pdh": float(s.dh[k - 1]), "pdl": float(s.dl[k - 1])})
    g = sorted([r for r in rows if r["pct"] > 0], key=lambda r: -r["pct"])[:p.picks_per_side]
    l = sorted([r for r in rows if r["pct"] < 0], key=lambda r: r["pct"])[:p.picks_per_side]
    return [dict(r, side="LONG") for r in g] + [dict(r, side="SHORT") for r in l]


def run(stocks: List[Stock], nifty: Dict[date, Dict[datetime, float]], risk: float, capital: float) -> List[dict]:
    p = replace(SP(), squareoff=time(14, 55), risk_inr=risk, capital=capital / MAX_TRADES_DAY)
    all_days = sorted({d for s in stocks for d in s.span})
    out = []
    for day in all_days:
        d = (EPOCH + timedelta(days=day)).date()
        if not (START <= d <= END):
            continue
        day_trades = []
        for r in scan(stocks, day, p):
            s = r["s"]
            t = run_stock(s.token, s.name, s.bars(day), [], d, r["side"], r["pdh"], r["pdl"], p,
                          nifty=nifty.get(d))
            if t:
                day_trades.append(t)
        for t in sorted(day_trades, key=lambda t: t.entry_t)[:MAX_TRADES_DAY]:
            sign = 1 if t.side == "LONG" else -1
            e_px = t.entry * (1 + sign * SLIP)
            x_px = t.exit_price * (1 - sign * SLIP)
            buy, sell = (e_px, x_px) if sign > 0 else (x_px, e_px)
            gross = (t.exit_price - t.entry) * t.qty * sign
            slip = (e_px - t.entry) * sign * t.qty + (t.exit_price - x_px) * sign * t.qty
            chg = equity_charges(t.qty, buy, sell)
            out.append(dict(day=d, t=t, gross=gross, slip=slip, chg=chg, net=gross - slip - chg,
                            capped=t.qty < int(risk // t.risk)))
    return out


def metrics(rows: List[dict], d0: date, d1: date) -> dict:
    rows = [r for r in rows if d0 <= r["day"] <= d1]
    n = len(rows)
    nets = [r["net"] for r in rows]
    wins = [x for x in nets if x > 0]
    losses = [x for x in nets if x <= 0]
    eq = peak = dd = 0.0
    for r in sorted(rows, key=lambda r: r["t"].entry_t):
        eq += r["net"]
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    by_day, by_month = defaultdict(float), defaultdict(float)
    for r in rows:
        by_day[r["day"]] += r["net"]
        by_month[(r["day"].year, r["day"].month)] += r["net"]
    months, cur = [], date(d0.year, d0.month, 1)
    while cur <= d1:
        months.append((cur.year, cur.month))
        cur = date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)
    return dict(n=n, win=100 * len(wins) / n if n else 0.0,
                pf=(sum(wins) / -sum(losses)) if losses and sum(losses) < 0 else float("inf"),
                gross=sum(r["gross"] for r in rows), chg=sum(r["chg"] for r in rows),
                slip=sum(r["slip"] for r in rows), net=sum(nets), dd=dd,
                worst_day=min(by_day.values()) if by_day else 0.0,
                pos_m=100 * sum(1 for m in months if by_month.get(m, 0) > 0) / len(months),
                capped=100 * sum(r["capped"] for r in rows) / n if n else 0.0,
                reasons=dict(sorted(((k, sum(1 for r in rows if r["t"].reason == k))
                                     for k in {r["t"].reason for r in rows}))))


PERIODS = [("IS  (25-Nov-24 → 24-May-26)", START, OOS_START - timedelta(days=1)),
           ("OOS (25-May-26 → 27-Nov-26)", OOS_START, END),
           ("OOS clean (25-May → 28-Oct-26)", OOS_START, R4_TUNED_FROM - timedelta(days=1)),
           ("Full 2Y", START, END)]
HEAD = ("| Period | Trades | Win % | Profit Factor | Gross P&L | Total Charges | Slippage Cost | Net P&L | "
        "Max Drawdown | Worst Day | Positive Months % |")


def table(rows: List[dict]) -> List[str]:
    lines = [HEAD, "|" + "---|" * 11]
    for name, a, b in PERIODS:
        m = metrics(rows, a, b)
        pf = "∞" if m["pf"] == float("inf") else f"{m['pf']:.2f}"
        lines.append(f"| {name} | {m['n']} | {m['win']:.1f} | {pf} | {m['gross']:+,.0f} | {m['chg']:,.0f} | "
                     f"{m['slip']:,.0f} | **{m['net']:+,.0f}** | {m['dd']:+,.0f} | {m['worst_day']:+,.0f} | "
                     f"{m['pos_m']:.0f} |")
    return lines


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--capital", type=float, default=50000.0, help="MIS margin used for the notional cap")
    ap.add_argument("--no-doc", action="store_true")
    a = ap.parse_args()
    os.chdir(ROOT)
    stocks = load_stocks()
    if not stocks:
        print("No data in backtest/cache_2y — run: python -m backtest.fetch_stock_2y")
        return
    print(f"Stocks in cache: {len(stocks)}  | loading NIFTY …", flush=True)
    nifty = _load_nifty(NIFTY_PKL)
    doc = [f"# R4 — 2-year walk-forward ({START} → {END})", "",
           f"Data: {len(stocks)} F&O stocks (today's F&O list), 5-min + daily from Angel One "
           f"(`backtest/fetch_stock_2y.py`), NIFTY 1-min from `data/bt_long_20241125_20261127.pkl`.",
           f"Run: `python -m backtest.r4_walkforward` (capital ₹{a.capital:,.0f} → notional cap "
           f"₹{a.capital * SP().leverage / MAX_TRADES_DAY:,.0f}/trade).", "",
           "Rules: R4 from `backtest/stock_lab.py` unchanged (VWAP retest, vol ≥1.2×, gap 0.3–5%, NIFTY trend ±0.3%, "
           "ladder-only exit, target nearest ORB/PDH/2R ≥1.5R) + square-off 14:55, price ₹100–5,000, "
           "10-day avg turnover ≥ ₹20 Cr, max 3 trades/day, `equity_charges()` on slipped prices, 0.05% slippage/side. "
           "IS = first 18 months, OOS = last 6 months; no parameter was changed for OOS.", ""]
    for label, risk in (("A — ₹300 risk/trade", 300.0), ("B — ₹500 risk/trade", 500.0)):
        rows = run(stocks, nifty, risk, a.capital)
        lines = table(rows)
        full = metrics(rows, START, END)
        print(f"\n=== Scenario {label} ===")
        print("\n".join(lines))
        print(f"exit reasons {full['reasons']} | qty capped by margin on {full['capped']:.0f}% of trades")
        doc += [f"## Scenario {label}", ""] + lines + [
            "", f"Exit reasons (2Y): {full['reasons']}. Qty capped by margin on {full['capped']:.0f}% of trades.", ""]
    doc += ["## Caveats", "",
            "* **R4 filters were picked on 29-Oct → 27-Nov-2026**, which sits inside OOS. The 'OOS clean' row "
            "ends 28-Oct-2026 and is the only truly unseen period.",
            "* Universe = today's F&O list (survivorship bias: stocks that dropped out since 2024 are missing).",
            "* Turnover filter uses the 10-day average daily turnover; the live scanner uses turnover traded by 09:31.",
            "* Max 3 trades/day is modelled; the live ₹200/day charge budget and open-risk room (≈1 trade/day "
            "today, see docs/STOCK_ENGINE_DEEP_DIVE.md) are not.",
            "* Fills: entry at signal close, SL/target at their price (gap through SL fills at the open), "
            "plus 0.05% slippage per side."]
    if not a.no_doc:
        open(DOC, "w", encoding="utf-8").write("\n".join(doc) + "\n")
        print(f"\nSaved {DOC}")


if __name__ == "__main__":
    main()
