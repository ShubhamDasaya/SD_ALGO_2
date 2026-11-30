"""
===============================================================================
TRADE CHARTS - see on the chart what the code saw (levels, VWAP, entry, SL, exit)
===============================================================================
  python -m backtest.charts            -> docs/charts/*.png (worst losers + best winners, 2 years)

Each chart: NIFTY candles (default 5-min), opening range box (09:15-10:00),
the VWAP the strategy used, previous-day high/low, entry ▲/▼, spot stop line, exit ✕,
and the result. If a level is drawn in the wrong place, the code is wrong.
===============================================================================
"""
import os
import glob
import pickle
from datetime import datetime, time, timedelta

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

from backtest.option_lab import Sim, P, CAL_K
from backtest.pricing import Pricer

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs", "charts")


def candles(bars, tf):
    out, cur = [], None
    for b in bars:
        k = b["timestamp"].replace(minute=b["timestamp"].minute // tf * tf)
        if cur is None or cur["t"] != k:
            if cur:
                out.append(cur)
            cur = {"t": k, "o": b["open"], "h": b["high"], "l": b["low"], "c": b["close"]}
        else:
            cur["h"], cur["l"], cur["c"] = max(cur["h"], b["high"]), min(cur["l"], b["low"]), b["close"]
    if cur:
        out.append(cur)
    return out


def plot_day(sim: Sim, day, trades, path, tf=5, title_extra=""):
    bars = sim.bars_by_day[day]
    ctx = sim.ctx(day)
    cs = candles(bars, tf)
    x = {c["t"]: i for i, c in enumerate(cs)}

    def xi(ts):
        k = ts.replace(minute=ts.minute // tf * tf, second=0)
        return x.get(k, min(x.values(), key=lambda v: abs(v)))

    fig, ax = plt.subplots(figsize=(15, 7))
    for i, c in enumerate(cs):
        col = "#16a34a" if c["c"] >= c["o"] else "#dc2626"
        ax.plot([i, i], [c["l"], c["h"]], color=col, lw=0.8)
        ax.add_patch(Rectangle((i - 0.35, min(c["o"], c["c"])), 0.7, max(abs(c["c"] - c["o"]), 0.5), color=col))
    orb = [b for b in bars if b["timestamp"].time() < time(10, 0)]
    oh, ol = max(b["high"] for b in orb), min(b["low"] for b in orb)
    ax.add_patch(Rectangle((0, ol), xi(datetime.combine(day, time(9, 55))) + 0.5, oh - ol, color="#3b82f6", alpha=0.10))
    ax.axhline(oh, color="#3b82f6", lw=1, ls="--"); ax.axhline(ol, color="#3b82f6", lw=1, ls="--")
    ax.text(len(cs) - 1, oh, " ORB H", color="#3b82f6", va="bottom", fontsize=8)
    ax.text(len(cs) - 1, ol, " ORB L", color="#3b82f6", va="top", fontsize=8)
    vw = [(xi(ts), v) for ts, v in sorted(ctx.vwap.items())]
    if vw:
        ax.plot([a for a, _ in vw], [b for _, b in vw], color="#f59e0b", lw=1.4, label="VWAP (strategy)")
    if ctx.pdh:
        ax.axhline(ctx.pdh, color="#991b1b", lw=1, ls=":"); ax.text(0, ctx.pdh, "PDH", color="#991b1b", fontsize=8, va="bottom")
        ax.axhline(ctx.pdl, color="#166534", lw=1, ls=":"); ax.text(0, ctx.pdl, "PDL", color="#166534", fontsize=8, va="top")
    lines = []
    for t in trades:
        i0, i1 = xi(t.entry_t - timedelta(minutes=1)), xi(t.exit_t - timedelta(minutes=1))
        up = t.side == "CE"
        ax.scatter(i0, t.spot_entry, marker="^" if up else "v", s=140, color="#1d4ed8", zorder=5)
        ax.plot([i0, i1], [t.spot_sl, t.spot_sl], color="#7c3aed", lw=1.2, ls="-.")
        ax.scatter(i1, t.spot_exit, marker="x", s=120, color="black", zorder=5)
        lines.append(f"{t.side} {t.strike} @{t.entry_t:%H:%M} ₹{t.entry:.0f}→₹{t.exit:.0f} {t.reason} net ₹{t.net:+,.0f}")
    step = max(len(cs) // 12, 1)
    ax.set_xticks(range(0, len(cs), step))
    ax.set_xticklabels([cs[i]["t"].strftime("%H:%M") for i in range(0, len(cs), step)], fontsize=8)
    ax.set_title(f"NIFTY {day:%d-%b-%Y %a} ({tf}-min){title_extra}\n" + " | ".join(lines), fontsize=10)
    ax.legend(loc="upper left", fontsize=8)
    ax.grid(alpha=0.15)
    fig.tight_layout()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fig.savefig(path, dpi=90)
    plt.close(fig)
    return path


def main():
    d = pickle.load(open(max(glob.glob("data/bt_long_*.pkl"), key=os.path.getsize), "rb"))
    sim = Sim(d, Pricer(CAL_K))
    p = P(entry="breakout", vwap_trend=0.75, exit="ladder", ladder=((0.5, -0.5), (1, 0), (2, 1), (4, 3.5)),
          ladder_trail=0.5, risk_inr=600, max_losses=1, day_loss_cap=700)
    trades = sim.run(p)
    by_day = {}
    for t in trades:
        by_day.setdefault(t.day, []).append(t)
    ranked = sorted(by_day.items(), key=lambda kv: sum(t.net for t in kv[1]))
    out = []
    for tag, items in (("loss", ranked[:6]), ("win", ranked[-3:])):
        for day, ts in items:
            out.append(plot_day(sim, day, ts, os.path.join(OUT, f"{tag}_{day}.png")))
    print("\n".join(out))


if __name__ == "__main__":
    main()
