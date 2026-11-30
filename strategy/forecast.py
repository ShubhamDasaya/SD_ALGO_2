"""
===============================================================================
PRE-MARKET FORECAST  ("Aaj ka Plan")  -  ready before 09:15
===============================================================================
  python -m strategy.forecast          (manual; the bot also runs it at 08:50 and 09:10)

What it prepares, all from real data:
  * NIFTY levels  : PDH / PDL / PDC, CPR (pivot, BC, TC), R1/R2/S1/S2
  * Volatility    : India VIX -> implied day move (1-sigma) and expected range
  * Gap           : pre-open value vs previous close (after 09:08)
  * Buying readiness (evidence-based, see docs/STRATEGY_REPORT.md):
        3-month backtest: the buy engine made +₹10.5k on days after a BIG previous-day
        range and -₹0.8k after a small one; a big gap also helped. It is a score, not a gate.
        Not used: CPR width (no edge found) and FII direction (52% hit-rate = coin flip).
  * Option chain  : call wall / put wall / PCR, ATM premium and 1-lot cost vs cash bucket
  * Plan per engine: buy triggers, selling status, stock watchlist (previous-day movers)
  * Risk budget   : limits for today, month P&L so far
Saved to data/forecasts/YYYY-MM-DD.json  and  .md
===============================================================================
"""
import os
import json
import math
import logging
from datetime import datetime, timedelta, date, time
from typing import Optional

from config import Config
from instruments import NIFTY_INDEX_TOKEN, INDIA_VIX_TOKEN

logger = logging.getLogger("Forecast")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(ROOT, "data", "forecasts")


def _r(x, n=1):
    return None if x is None else round(float(x), n)


class PremarketForecast:
    def __init__(self, connector, instruments, oi_flow=None, ledger=None):
        self.conn, self.inst, self.oi, self.ledger = connector, instruments, oi_flow, ledger
        self.latest: dict = {"status": "NOT_READY", "note": "Forecast will be prepared at 08:50."}

    # ------------------------------------------------------------------
    def _trading_day(self, now: datetime) -> date:
        """Session the plan is for: today before 15:30 on a weekday, else the next weekday."""
        d = now.date()
        if now.time() > time(15, 30) or d.weekday() >= 5:
            d += timedelta(days=1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        return d

    def generate(self, now: Optional[datetime] = None) -> dict:
        now = now or datetime.now()
        if not self.conn:
            self.latest = {"status": "NO_BROKER", "note": "Angel One login needed for the forecast."}
            return self.latest
        day = self._trading_day(now)
        f = {"status": "READY", "for_date": str(day), "generated_at": now.strftime("%Y-%m-%d %H:%M"),
             "is_expiry_day": self.inst.is_expiry_day(day) if self.inst else False}
        exp = self.inst.nearest_expiry(day) if self.inst else None
        f["expiry"] = str(exp) if exp else None

        # ---------------- NIFTY levels
        daily = self.conn.get_candles("NSE", NIFTY_INDEX_TOKEN, "ONE_DAY", now - timedelta(days=15), now)
        prev = [x for x in daily if x["timestamp"].date() < day]
        if not prev:
            self.latest = {"status": "NO_DATA", "note": "No previous-day NIFTY candle."}
            return self.latest
        y = prev[-1]
        H, L, C = y["high"], y["low"], y["close"]
        P = (H + L + C) / 3
        BC = (H + L) / 2
        TC = 2 * P - BC
        f["levels"] = {"prev_date": str(y["timestamp"].date()), "pdh": _r(H), "pdl": _r(L), "pdc": _r(C),
                       "pivot": _r(P), "cpr_top": _r(max(TC, BC)), "cpr_bottom": _r(min(TC, BC)),
                       "r1": _r(2 * P - L), "s1": _r(2 * P - H), "r2": _r(P + (H - L)), "s2": _r(P - (H - L)),
                       "cpr_width_pct": _r(abs(TC - BC) / C * 100, 3)}

        # ---------------- volatility, gap
        q = self.conn.get_quotes({"NSE": [NIFTY_INDEX_TOKEN, INDIA_VIX_TOKEN]}, mode="FULL")
        vix = float(q.get(INDIA_VIX_TOKEN, {}).get("ltp") or 0) or None
        spot_q = q.get(NIFTY_INDEX_TOKEN, {})
        idm = C * (vix or 15) / 100 / math.sqrt(252)
        f["volatility"] = {"vix": _r(vix, 2), "implied_day_move": _r(idm, 0),
                           "expected_high": _r(C + idm, 0), "expected_low": _r(C - idm, 0),
                           "prev_range": _r(H - L, 0), "prev_range_vs_idm": _r((H - L) / idm, 2)}
        gap = None
        feed = str(spot_q.get("exchFeedTime", ""))
        if day == now.date() and now.time() >= time(9, 8) and day.strftime("%d-%b-%Y") in feed:
            open_px = float(spot_q.get("open") or spot_q.get("ltp") or 0)
            if open_px:
                gap = open_px - C
        f["gap"] = {"points": _r(gap, 0), "vs_idm": _r(gap / idm, 2) if gap is not None else None,
                    "note": "pre-open not available yet (updates at 09:10)" if gap is None else
                    f"{'Gap-up' if gap > 0 else 'Gap-down'} {abs(gap):.0f} pts ({abs(gap) / idm:.2f}x IDM)"}

        # ---------------- buying readiness (score, not a gate)
        score = 0
        reasons = []
        pr = (H - L) / idm
        if pr >= 1.0:
            score += 2; reasons.append(f"pichhle session ki range badi thi ({pr:.2f}x IDM) — backtest mein aise din buying ke liye sabse achhe rahe")
        elif pr >= 0.8:
            score += 1; reasons.append(f"pichhle session ki range normal thi ({pr:.2f}x IDM)")
        else:
            reasons.append(f"pichhle session ki range chhoti thi ({pr:.2f}x IDM) — backtest mein aise din buying kamzor rahi")
        if gap is not None and abs(gap) / idm >= 0.3:
            score += 1; reasons.append("bada gap — din mein range zyada hone ki sambhavna")
        if vix and vix >= 18:
            score += 1; reasons.append(f"VIX {vix:.1f} oonchi — moves bade, premium bhi mehenge")
        elif vix and vix < 12:
            score -= 1; reasons.append(f"VIX {vix:.1f} kam — moves chhote")
        f["readiness"] = {"score": score, "label": "HIGH" if score >= 2 else "NORMAL" if score >= 1 else "LOW",
                          "reasons": reasons,
                          "evidence": "3 mahine: badi prev-range ke baad buy engine +₹10.5k, chhoti ke baad -₹0.8k. "
                                      "Direction ka koi bharosemand signal nahi mila (FII 52%, CPR 0 edge)."}

        # ---------------- option chain + premium cost
        chain = {}
        if self.oi:
            try:
                st = self.oi.refresh(spot_q.get("ltp") or C, now)
                chain = {"call_wall": st.get("call_wall"), "put_wall": st.get("put_wall"), "pcr": st.get("pcr")}
            except Exception as e:
                logger.debug(f"chain: {e}")
        atm = int(round(float(spot_q.get("ltp") or C) / 50) * 50)
        lot = self.inst.nifty_lot_size(Config.LOT_SIZE) if self.inst else Config.LOT_SIZE
        prem = {}
        for t in ("CE", "PE"):
            c = self.inst.get_option(atm, t, exp) if self.inst else None
            if c:
                lq = self.conn.get_quotes({"NFO": [c["token"]]}, mode="LTP").get(c["token"], {})
                px = float(lq.get("ltp") or 0)
                prem[t] = {"symbol": c["symbol"], "premium": _r(px, 2), "lot_cost": _r(px * lot, 0),
                           "fits_cash": px * lot <= Config.CAPITAL_OPTIONS_BUY}
        chain.update({"atm": atm, "lot_size": lot, "atm_premiums": prem})
        f["option_chain"] = chain

        # ---------------- engine plans
        lv = f["levels"]
        above = sorted([x for x in (lv["pdh"], lv["r1"], lv["r2"], chain.get("call_wall")) if x and x > C])[:3]
        below = sorted([x for x in (lv["pdl"], lv["s1"], lv["s2"], chain.get("put_wall")) if x and x < C], reverse=True)[:3]
        f["plan_buy"] = {
            "CE": f"10:00 ke baad 5-min close ORB high (09:15-10:00 range) ke upar, VWAP ke upar, aur din ki ≥75% "
                  f"candles VWAP ke upar. Upar resistance: {', '.join(f'{x:.0f}' for x in above) or '-'}.",
            "PE": f"10:00 ke baad 5-min close ORB low ke neeche, VWAP ke neeche, ≥75% candles VWAP ke neeche. "
                  f"Neeche support: {', '.join(f'{x:.0f}' for x in below) or '-'}.",
            "risk": f"₹{Config.BUY_RISK_PER_TRADE_INR:.0f}/trade, pehla loss = options band. Profit ladder: +0.5R par SL aadha, "
                    f"+1R par break-even, +2R par +1R lock, +4R par +3.5R, phir {Config.BUY_LADDER_TRAIL}R trail. "
                    f"Entry 10:00-{Config.BUY_ENTRY_END:%H:%M}, exit 14:45.",
            "skip_if": f"ORB range > max({Config.BUY_MAX_ORB_SPAN_PTS:.0f}, 0.65x IDM ≈ {0.65 * idm:.0f}) pts.",
        }
        if Config.SELL_MODE == "WEEKLY_SPREAD":
            f["plan_sell"] = (f"Weekly trend spread (paper{'' if not Config.SELL_WEEKLY_ALLOW_LIVE else '/LIVE'}): Wednesday "
                              f"{Config.SELL_WEEKLY_ENTRY_TIME:%H:%M}, NIFTY 20-din average ke upar = bull put, neeche = bear call, "
                              f"short strike 0.8x expected move door, {Config.SELL_WEEKLY_WING_PTS} pt wing pehle. Stop 0.7x credit "
                              f"(max ₹{Config.SELL_WEEKLY_MAX_LOSS_INR:,.0f}), ladder +30%/45%/60%, target 85%, expiry din 15:10 exit."
                              + (" Aaj ENTRY ka din hai." if exp and (exp - day).days == Config.SELL_WEEKLY_ENTRY_DTE
                                 else ""))
        elif Config.SELL_MODE == "OFF":
            f["plan_sell"] = "OFF."
        else:
            f["plan_sell"] = f"{Config.SELL_MODE} (paper research)."
        f["plan_stocks"] = self._stock_watch(now, day)

        # ---------------- risk budget
        month = self.ledger.monthly_net if self.ledger else 0.0
        f["risk"] = {"options_day_cap": Config.MAX_DAILY_LOSS_INR, "stocks_day_cap": Config.STOCK_MAX_DAILY_LOSS_INR,
                     "bot_day_cap": Config.MAX_DAILY_LOSS_TOTAL_INR, "charge_budget": Config.DAILY_CHARGE_BUDGET_INR,
                     "month_pnl": _r(month, 0), "month_cap": Config.MAX_MONTHLY_LOSS_INR,
                     "month_room": _r(Config.MAX_MONTHLY_LOSS_INR + month, 0)}
        f["fii"] = (self.oi.fii if self.oi else {}) or {}
        f["checklist"] = [
            f"Trading account mein kam se kam ₹{Config.CAPITAL_OPTIONS_BUY:,.0f} CASH (option premium pledge se nahi bharta)",
            "Holdings pledge karke margin dekh lo (Angel app → Funds)",
            "Bot 09:10 se pehle chalu ho (run_option_bot.bat)",
            f"Mode check: {Config.ENVIRONMENT}",
        ]
        self.latest = f
        self._save(f)
        logger.info(f"🗓️ Forecast ready for {day}: readiness {f['readiness']['label']}, IDM ±{idm:.0f}, "
                    f"PDH {lv['pdh']} PDL {lv['pdl']}, walls {chain.get('call_wall')}/{chain.get('put_wall')}")
        return f

    # ------------------------------------------------------------------
    def _stock_watch(self, now: datetime, day: date) -> dict:
        """Previous session's F&O movers with volume >= 1.5x 10-day average (final picks happen at 09:31)."""
        try:
            uni = self.inst.fno_stock_universe()
            by = {u["token"]: u for u in uni}
            qs = self.conn.get_quotes({"NSE": list(by)}, mode="FULL")
            rows = []
            for tok, q in qs.items():
                ltp = float(q.get("ltp") or 0)
                if not (Config.STOCK_MIN_PRICE <= ltp <= Config.STOCK_MAX_PRICE):
                    continue
                pct = float(q.get("percentChange") or 0)
                if abs(pct) > Config.STOCK_MAX_ABS_PCT_CHANGE:
                    continue
                rows.append((tok, pct, float(q.get("tradeVolume") or 0), q))
            out = {"LONG": [], "SHORT": []}
            for side, cands in (("LONG", sorted([r for r in rows if r[1] > 0], key=lambda r: -r[1])[:12]),
                                ("SHORT", sorted([r for r in rows if r[1] < 0], key=lambda r: r[1])[:12])):
                for tok, pct, vol, q in cands:
                    d = self.conn.get_candles("NSE", tok, "ONE_DAY", now - timedelta(days=20), now)
                    hist = [x for x in d if x["timestamp"].date() < day]
                    if len(hist) < 6:
                        continue
                    last, base = hist[-1], hist[-11:-1]
                    avg = sum(x["volume"] for x in base) / len(base)
                    rv = last["volume"] / avg if avg else 0
                    if rv < 1.5:
                        continue
                    out[side].append({"name": by[tok]["name"], "pct": _r(pct, 2), "rvol": _r(rv, 1),
                                      "pdh": _r(last["high"], 2), "pdl": _r(last["low"], 2), "close": _r(last["close"], 2)})
                    if len(out[side]) >= Config.STOCK_PICKS_PER_SIDE:
                        break
            out["note"] = ("Pichhle session ke volume wale movers (pehle se dekh lo). Final 5+5 picks 09:31 par live scan se; "
                           f"entry sirf {Config.STOCK_ENTRY_END:%H:%M} tak, trend-day filter on.")
            return out
        except Exception as e:
            return {"LONG": [], "SHORT": [], "note": f"watchlist error: {e}"}

    # ------------------------------------------------------------------
    def _save(self, f: dict):
        try:
            # 1. Primary: Save to MongoDB
            if getattr(Config, "USE_MONGODB", True):
                try:
                    from database import get_db
                    db = get_db()
                    db.save_forecast(f["for_date"], f)
                except Exception as ex:
                    logger.debug(f"Could not save forecast to MongoDB: {ex}")

            # 2. Local files backup
            os.makedirs(OUT_DIR, exist_ok=True)
            base = os.path.join(OUT_DIR, f["for_date"])
            with open(base + ".json", "w", encoding="utf-8") as fh:
                json.dump(f, fh, indent=2, ensure_ascii=False, default=str)
            with open(base + ".md", "w", encoding="utf-8") as fh:
                fh.write(self.to_markdown(f))
        except Exception as e:
            logger.warning(f"forecast save failed: {e}")

    @staticmethod
    def to_markdown(f: dict) -> str:
        lv, vo, rd, ch = f["levels"], f["volatility"], f["readiness"], f["option_chain"]
        L = [f"# Aaj ka Plan — {f['for_date']}  (generated {f['generated_at']})", ""]
        L.append(f"**Expiry:** {f['expiry']}{'  — AAJ EXPIRY DAY' if f['is_expiry_day'] else ''}")
        L.append(f"**Buying readiness: {rd['label']}** (score {rd['score']})")
        L += [f"- {r}" for r in rd["reasons"]] + [f"- _{rd['evidence']}_", ""]
        L.append("## NIFTY levels")
        L.append(f"PDH {lv['pdh']} | PDL {lv['pdl']} | PDC {lv['pdc']} | CPR {lv['cpr_bottom']}–{lv['cpr_top']} | "
                 f"R1 {lv['r1']} R2 {lv['r2']} | S1 {lv['s1']} S2 {lv['s2']}")
        L.append(f"VIX {vo['vix']} → expected move ±{vo['implied_day_move']} (range {vo['expected_low']}–{vo['expected_high']}). "
                 f"Gap: {f['gap']['note']}")
        L.append(f"Option chain: call wall {ch.get('call_wall')} | put wall {ch.get('put_wall')} | PCR {ch.get('pcr')} | "
                 + " | ".join(f"ATM {k} ₹{v['premium']} (lot ₹{v['lot_cost']}{'' if v['fits_cash'] else ', cash kam'})"
                              for k, v in ch.get("atm_premiums", {}).items()))
        L += ["", "## Engine 1 — Option buying", f"- **CE:** {f['plan_buy']['CE']}", f"- **PE:** {f['plan_buy']['PE']}",
              f"- **Risk:** {f['plan_buy']['risk']}", f"- **Skip:** {f['plan_buy']['skip_if']}",
              "", "## Engine 2 — Option selling", f"- {f['plan_sell']}", "", "## Engine 3 — Stocks"]
        for side in ("LONG", "SHORT"):
            rows = f["plan_stocks"].get(side, [])
            L.append(f"- **{side}:** " + (", ".join(f"{x['name']} ({x['pct']:+}%, {x['rvol']}x vol, PDH {x['pdh']} / PDL {x['pdl']})"
                                                     for x in rows) or "-"))
        L.append(f"- {f['plan_stocks'].get('note', '')}")
        r = f["risk"]
        L += ["", "## Risk budget",
              f"Options ₹{r['options_day_cap']:.0f} | Stocks ₹{r['stocks_day_cap']:.0f} | Bot ₹{r['bot_day_cap']:.0f}/day | "
              f"charges ₹{r['charge_budget']:.0f}/day | month P&L ₹{r['month_pnl']} (room ₹{r['month_room']})",
              f"FII: {f.get('fii', {}).get('note', '-')}", "", "## Checklist"] + [f"- [ ] {c}" for c in f["checklist"]]
        return "\n".join(L) + "\n"


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    from angel_connector import get_shared_connector
    from instruments import InstrumentMaster
    from strategy.oi_flow import OIFlow
    from execution.risk_ledger import get_ledger
    conn = get_shared_connector()
    inst = InstrumentMaster()
    oi = OIFlow(conn, inst)
    oi.load_fii()
    fc = PremarketForecast(conn, inst, oi, get_ledger()).generate()
    print("\n" + (PremarketForecast.to_markdown(fc) if fc.get("status") == "READY" else str(fc)))
