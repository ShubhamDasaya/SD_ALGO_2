"""
===============================================================================
POSITIONAL WEEKLY OPTION-SELLING LAB  (hedged, held overnight to expiry)
===============================================================================
  python -m backtest.positional_lab

Why: intraday selling lost money (charges > intraday theta). The big theta of a
weekly option is earned OVERNIGHT and in the last 2 days, so this lab holds a
defined-risk spread from entry day to the Tuesday expiry (or exits early).

Entry : chosen weekday at ENTRY_TIME on 1-min NIFTY data
Strikes: short = spot ± z x expected move to expiry (EM = spot x VIX x sqrt(T)),
        wing = short ± WING pts (always bought)
Kinds : CONDOR (both sides) | TREND (one spread: bull-put above the 20-day average,
        bear-call below) | PUT (bull-put only)
Exit  : checked every minute (as live) · target = TGT x credit, stop = loss >= SL x credit, else 15:15 on expiry day
Premiums: Black-Scholes with IV = VIX x calibrated factor (see pricing.py). OTM error
        is larger (10-25%) than ATM, so treat results as directional evidence.
===============================================================================
"""
import glob
import math
import pickle
import itertools
import statistics
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from backtest.option_lab import Sim, CAL_K
from backtest.pricing import Pricer
from execution.order_manager import OrderManager

CHECK_EVERY_MIN = 1      # 1 = every minute like the live engine (5 was optimistic: it missed 09:15 gap spikes)


@dataclass
class SP:
    kind: str = "CONDOR"
    entry_wd: int = 3           # 0=Mon .. 4=Fri  (expiry is Tuesday = 1)
    entry_time: time = time(14, 30)
    z: float = 1.0
    wing: int = 100
    tgt: float = 0.6
    sl: float = 1.5
    lot: int = 65
    ladder: tuple = ()
    entry_dte: int = 0          # >0: enter when the next expiry is this many days away (overrides entry_wd)          # ((profit_frac_of_credit, lock_frac_of_credit), ...) e.g. ((0.3, -0.5), (0.45, 0.0))


def run(sim: Sim, p: SP, closes_by_day):
    days = sim.days
    trades = []
    for i, day in enumerate(days):
        exp = sim.expiry_for(day + timedelta(days=1)) if p.entry_dte else sim.expiry_for(day)
        if p.entry_dte:
            if (exp - day).days != p.entry_dte:
                continue
        elif day.weekday() != p.entry_wd:
            continue
        if exp <= day:
            continue
        bars = [b for d in days[i:] if d <= exp for b in sim.bars_by_day[d]]
        e_idx = next((k for k, b in enumerate(bars) if b["timestamp"].date() == day
                      and b["timestamp"].time() >= p.entry_time), None)
        if e_idx is None:
            continue
        b0 = bars[e_idx]
        ts0, spot = b0["timestamp"] + timedelta(minutes=1), b0["close"]
        vix = sim.vix.get(b0["timestamp"], 15.0)
        t_yrs = max((datetime.combine(exp, time(15, 30)) - ts0).total_seconds() / (365 * 86400), 1 / 365)
        em = spot * vix / 100 * math.sqrt(t_yrs)
        prev = [c for d, c in closes_by_day if d < day][-20:]
        trend_up = len(prev) == 20 and spot > statistics.mean(prev)
        legs = []
        if p.kind in ("CONDOR", "PUT") or (p.kind == "TREND" and trend_up):
            k = int(math.floor((spot - p.z * em) / 50) * 50)
            legs += [(k, "PE", -1), (k - p.wing, "PE", +1)]
        if p.kind == "CONDOR" or (p.kind == "TREND" and not trend_up):
            k = int(math.ceil((spot + p.z * em) / 50) * 50)
            legs += [(k, "CE", -1), (k + p.wing, "CE", +1)]

        def px(s, ts):
            return {(k, o): sim.pr.price(s, k, o, ts, exp, sim.vix.get(ts - timedelta(minutes=1), vix))
                    for k, o, _ in legs}
        p0 = px(spot, ts0)
        credit = sum(-sg * p0[(k, o)] for k, o, sg in legs)
        if credit < 5:
            continue
        exit_px, reason, ts_exit = None, "EXPIRY", None
        stop_frac = -p.sl                      # stop when pnl <= stop_frac x credit
        peak = 0.0
        for b in bars[e_idx + 1:]:
            ts = b["timestamp"] + timedelta(minutes=1)
            if CHECK_EVERY_MIN > 1 and b["timestamp"].minute % CHECK_EVERY_MIN and                     not (b["timestamp"].date() == exp and b["timestamp"].time() >= time(15, 14)):
                continue
            cur = px(b["close"], ts)
            cost = sum(-sg * cur[(k, o)] for k, o, sg in legs)
            pnl_pts = credit - cost
            peak = max(peak, pnl_pts / credit)
            for trig, lock in p.ladder:
                if peak >= trig:
                    stop_frac = max(stop_frac, lock)
            if p.ladder and pnl_pts / credit <= stop_frac and stop_frac > -p.sl:
                exit_px, reason, ts_exit = cur, "LADDER", ts
                break
            if pnl_pts >= p.tgt * credit:
                exit_px, reason, ts_exit = cur, "TARGET", ts
                break
            if -pnl_pts >= p.sl * credit:
                exit_px, reason, ts_exit = cur, "STOP", ts
                break
            if b["timestamp"].date() == exp and b["timestamp"].time() >= time(15, 14):
                exit_px, reason, ts_exit = cur, "EXPIRY", ts
                break
        if exit_px is None:
            continue
        cost = sum(-sg * exit_px[(k, o)] for k, o, sg in legs)
        gross = (credit - cost) * p.lot
        ch_legs = [{"buy": exit_px[(k, o)], "sell": p0[(k, o)]} if sg < 0 else {"buy": p0[(k, o)], "sell": exit_px[(k, o)]}
                   for k, o, sg in legs]
        charges = OrderManager.calculate_charges(ch_legs, p.lot)["total_taxes"]
        max_loss = (p.wing - credit / (2 if p.kind == "CONDOR" else 1)) * p.lot
        trades.append({"day": day, "exp": exp, "credit": round(credit, 1), "reason": reason,
                       "net": round(gross - charges, 0), "charges": round(charges, 0), "max_loss": round(max_loss, 0),
                       "exit": ts_exit})
    return trades


def summary(trades, days):
    n = len(days)
    parts = [days[:n // 3], days[n // 3:2 * n // 3], days[2 * n // 3:]]
    nets = [t["net"] for t in trades]
    eq = pk = dd = 0
    for v in nets:
        eq += v; pk = max(pk, eq); dd = min(dd, eq - pk)
    return {"n": len(trades), "net": round(sum(nets)), "win%": round(100 * sum(v > 0 for v in nets) / max(len(nets), 1)),
            "worst": round(min(nets or [0])), "maxDD": round(dd),
            "thirds": [round(sum(t["net"] for t in trades if t["day"] in q)) for q in parts],
            "max_loss_cap": round(max([t["max_loss"] for t in trades] or [0]))}


def main():
    d = pickle.load(open(glob.glob("data/bt_long_*.pkl")[0], "rb"))
    sim = Sim(d, Pricer(CAL_K))
    closes = [(x["timestamp"].date(), x["close"]) for x in d["nifty_daily"]]
    rows = []
    for kind, wd, z, wing, tgt, sl in itertools.product(("CONDOR", "TREND", "PUT"), (2, 3, 4), (0.8, 1.0, 1.3),
                                                       (100, 200), (0.5, 0.7), (1.0, 2.0)):
        p = SP(kind=kind, entry_wd=wd, z=z, wing=wing, tgt=tgt, sl=sl)
        s = summary(run(sim, p, closes), sim.days)
        rows.append((p, s))
    rows.sort(key=lambda r: (min(r[1]["thirds"]) > 0, r[1]["net"]), reverse=True)
    wdn = "MTWTF"
    print(f"{'kind':7}{'entry':6}{'z':>5}{'wing':>6}{'tgt':>5}{'sl':>5}{'n':>4}{'net':>8}{'win%':>6}{'worst':>8}{'maxDD':>8}{'maxloss':>9}  thirds")
    for p, s in rows[:15]:
        print(f"{p.kind:7}{wdn[p.entry_wd]:6}{p.z:>5}{p.wing:>6}{p.tgt:>5}{p.sl:>5}{s['n']:>4}{s['net']:>8}{s['win%']:>6}"
              f"{s['worst']:>8}{s['maxDD']:>8}{s['max_loss_cap']:>9}  {s['thirds']}")
    print("all-thirds positive:", sum(1 for _, s in rows if min(s["thirds"]) > 0), "/", len(rows),
          "| median net:", sorted(s["net"] for _, s in rows)[len(rows) // 2])
    return sim, rows


if __name__ == "__main__":
    main()
