"""
===============================================================================
STOCK INTRADAY STRATEGY  -  VWAP + PDH/PDL + 15-min ORB (per stock, pure logic)
===============================================================================
LONG  (stock comes from TOP GAINERS list):
  * closed 5m candle CLOSE > 15m ORB high (09:15-09:30 candle high)
  * close > VWAP (exchange average traded price)
  * close > PDH  OR  PDH is far away (>= 1R above) so it is not resistance
  * breakout bar volume >= STOCK_BAR_VOL_MULT x average 5m volume today
  SL     = max(VWAP, ORB high - (ORB range x 0.5)) bounded to [0.3%, 1.0%] of price
  No fixed target (STOCK_TARGET_RR=0): at 1R book 50% & move SL to cost (C2C);
  runner trailed under VWAP until it is hit or 14:45
SHORT (stock comes from TOP LOSERS list) = exact mirror with ORB low / PDL.
One trade per stock per day.
===============================================================================
"""
from dataclasses import dataclass, field
from datetime import time
from typing import Optional, List, Dict
from config import Config
from strategy.exits import ladder_stop_price

ROOM_R = 2.0      # need >= 2R of room before PDH (long) / PDL (short), else it is resistance/support
EST_STOCK_CHARGES = 65.0      # 2-3 orders (partial exit) + STT/fees


@dataclass
class StockSetup:
    name: str
    token: str
    symbol: str
    side: str                       # "LONG" (gainer) or "SHORT" (loser)
    pdh: float
    pdl: float
    orb_high: float
    orb_low: float
    pct_change: float = 0.0
    rvol: float = 0.0
    turnover_cr: float = 0.0
    traded_today: bool = False
    bars_5m: List[Dict] = field(default_factory=list)
    status: str = "WATCHING"
    vw_above: int = 0
    vw_total: int = 0
    note: str = ""


def evaluate_entry(s: StockSetup, bar: Dict, vwap: float, bar_close_time: time) -> Optional[Dict]:
    """bar = just-closed 5-min candle. Returns entry dict or None."""
    if s.traded_today or not (Config.STOCK_SCAN_TIME <= bar_close_time <= Config.STOCK_ENTRY_END):
        return None
    prev = s.bars_5m[:-1]
    vols = [b["volume"] for b in prev if b["volume"] > 0]
    avg_vol = sum(vols) / len(vols) if vols else 0.0
    vol_ok = avg_vol > 0 and bar["volume"] >= Config.STOCK_BAR_VOL_MULT * avg_vol
    cl = bar["close"]
    orb_rng = max(s.orb_high - s.orb_low, cl * 0.002)

    def _bounded(entry, raw_sl, is_long):
        dist = abs(entry - raw_sl)
        dist = min(max(dist, entry * Config.STOCK_MIN_SL_PCT / 100), entry * Config.STOCK_MAX_SL_PCT / 100)
        return round(entry - dist, 2) if is_long else round(entry + dist, 2), dist

    if Config.STOCK_VWAP_TREND_MIN and s.vw_total >= 6:
        share = s.vw_above / s.vw_total if s.side == "LONG" else 1 - s.vw_above / s.vw_total
        if share < Config.STOCK_VWAP_TREND_MIN:
            s.note = f"Wait: not a trend day ({share:.0%} on {s.side} side of VWAP)"
            return None
    if s.side == "LONG":
        if not (cl > s.orb_high and cl > vwap):
            s.note = f"Wait: need close > ORB-H {s.orb_high:.2f} & VWAP {vwap:.2f}"
            return None
        sl, risk = _bounded(cl, max(vwap, s.orb_high - 0.5 * orb_rng), True)
        if cl <= s.pdh and (s.pdh - cl) < risk * ROOM_R:
            s.note = f"Wait: PDH {s.pdh:.2f} resistance overhead"
            return None
        if not vol_ok:
            s.note = "Wait: breakout bar volume too low"
            return None
        return {"side": "LONG", "entry": cl, "sl": sl, "risk": risk,
                "target": round(cl + Config.STOCK_TARGET_RR * risk, 2) if Config.STOCK_TARGET_RR else None,
                "reason": f"Close {cl:.2f} > ORB-H {s.orb_high:.2f}, > VWAP {vwap:.2f}, PDH {s.pdh:.2f}, vol {bar['volume']/max(avg_vol,1):.1f}x"}

    if s.side == "SHORT":
        if not (cl < s.orb_low and cl < vwap):
            s.note = f"Wait: need close < ORB-L {s.orb_low:.2f} & VWAP {vwap:.2f}"
            return None
        sl, risk = _bounded(cl, min(vwap, s.orb_low + 0.5 * orb_rng), False)
        if cl >= s.pdl and (cl - s.pdl) < risk * ROOM_R:
            s.note = f"Wait: PDL {s.pdl:.2f} support below"
            return None
        if not vol_ok:
            s.note = "Wait: breakdown bar volume too low"
            return None
        return {"side": "SHORT", "entry": cl, "sl": sl, "risk": risk,
                "target": round(cl - Config.STOCK_TARGET_RR * risk, 2) if Config.STOCK_TARGET_RR else None,
                "reason": f"Close {cl:.2f} < ORB-L {s.orb_low:.2f}, < VWAP {vwap:.2f}, PDL {s.pdl:.2f}, vol {bar['volume']/max(avg_vol,1):.1f}x"}
    return None


def position_qty(entry: float, risk_per_share: float, capital_free: float) -> int:
    by_risk = int(Config.STOCK_RISK_PER_TRADE_INR // max(risk_per_share, 0.01))
    by_margin = int((capital_free * Config.STOCK_MIS_LEVERAGE) // max(entry, 0.01))
    return max(min(by_risk, by_margin), 0)


def manage_position(pos: Dict, ltp: float, vwap: float, now_t: time) -> Optional[str]:
    """
    Tick-level management. Mutates pos (partial / trailing). Returns exit reason
    for the REMAINING qty, or 'PARTIAL' when half should be booked, else None.
    """
    long = pos["side"] == "LONG"
    pnl_ps = (ltp - pos["entry"]) if long else (pos["entry"] - ltp)
    pos["ltp"] = ltp
    pos["unrealized_pnl"] = round(pnl_ps * pos["qty"] + pos.get("booked_pnl", 0.0), 2)
    if now_t >= Config.STOCK_SQUAREOFF_TIME:
        return "EOD_SQUAREOFF"
    if Config.STOCK_EXIT_MODE == "LADDER":                 # profit ladder, no partial booking
        pos["peak"] = max(pos.get("peak", pos["entry"]), ltp) if long else min(pos.get("peak", pos["entry"]), ltp)
        lvl = ladder_stop_price(pos["entry"], pos["risk"], pos["peak"], long, Config.STOCK_LADDER,
                                Config.STOCK_LADDER_TRAIL, EST_STOCK_CHARGES / max(pos["qty"], 1))
        if lvl is not None:
            pos["sl"] = round(max(pos["sl"], lvl) if long else min(pos["sl"], lvl), 2)
        if (long and ltp <= pos["sl"]) or (not long and ltp >= pos["sl"]):
            locked = (pos["sl"] - pos["entry"]) * (1 if long else -1)
            return "TRAIL_EXIT" if locked > 0.01 else "LADDER_EXIT" if locked > -pos["risk"] + 1e-6 else "STOP_LOSS_HIT"
        return None
    if (long and ltp <= pos["sl"]) or (not long and ltp >= pos["sl"]):
        return "BREAK_EVEN_EXIT" if pos.get("partial_done") else "STOP_LOSS_HIT"
    tgt = pos.get("target")
    if tgt and ((long and ltp >= tgt) or (not long and ltp <= tgt)):
        return "TARGET_HIT"
    if not pos.get("partial_done") and pnl_ps >= Config.STOCK_PARTIAL_AT_R * pos["risk"] and pos["qty"] >= 2:
        return "PARTIAL"
    if pos.get("partial_done") and vwap > 0:            # trail runner with VWAP
        if long:
            pos["sl"] = max(pos["sl"], round(vwap - 0.1 * pos["risk"], 2))
        else:
            pos["sl"] = min(pos["sl"], round(vwap + 0.1 * pos["risk"], 2))
    return None


def equity_charges(qty: int, buy_price: float, sell_price: float) -> float:
    buy_v, sell_v = qty * buy_price, qty * sell_price
    brk = min(Config.EQ_BROKERAGE_PER_ORDER, buy_v * Config.EQ_BROKERAGE_PCT) + \
          min(Config.EQ_BROKERAGE_PER_ORDER, sell_v * Config.EQ_BROKERAGE_PCT)
    stt = sell_v * Config.EQ_STT_SELL_PCT
    exch = (buy_v + sell_v) * Config.EQ_EXCHANGE_PCT
    sebi = (buy_v + sell_v) * Config.SEBI_TURNOVER_PERCENT
    gst = (brk + exch + sebi) * Config.GST_PERCENT
    stamp = buy_v * Config.EQ_STAMP_BUY_PCT
    return round(brk + stt + exch + sebi + gst + stamp, 2)
