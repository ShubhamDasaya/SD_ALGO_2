"""
===============================================================================
NIFTY INDEX ENGINE  -  turns 1-minute NIFTY candles into option-buy / spread signals
===============================================================================
Day context (all real data, fed in by main.py):
    PDH / PDL ..... previous day high / low
    ORB ........... 09:15-10:00 opening range (built here from 1-min candles)
    VWAP .......... NIFTY near-month future avgPrice shifted onto the index
    India VIX ..... for the implied day move (IDM = spot x VIX / 100 / sqrt(252))
Signals are evaluated on CLOSED 5-minute candles built from the 1-minute feed.
Candles outside 09:15-15:30 are ignored (the feed keeps running after hours).

BUY  - "VWAP Trend-Day ORB Breakout"  (10:00-13:30, chosen by a 3-month backtest)
    CE: 5m close > ORB high, close > VWAP, >= 75% of today's 1m closes above VWAP,
        close in the top 35% of the bar, breakout not over-extended, not stuck
        just under PDH.  PE: mirror image.  One trade per direction per day.
    The order manager owns the exits (₹-risk SL, spot invalidation, C2C, ratchet trail).

SELL - research mode only (Config.SELL_MODE = "EXPIRY_SPREAD"): on a quiet expiry
    day, a credit spread beyond the day's extreme on the side away from price.
===============================================================================
"""
import logging
import math
from datetime import datetime, time, timedelta
from typing import Dict, List, Optional

from config import Config

logger = logging.getLogger("IndexEngine")

SESSION_OPEN, SESSION_CLOSE = time(9, 15), time(15, 30)


def _naive(ts: datetime) -> datetime:
    return ts.replace(tzinfo=None) if getattr(ts, "tzinfo", None) else ts


class IndexEngine:
    def __init__(self):
        self.india_vix: Optional[float] = None
        self.is_expiry_day = False
        self.pdh: Optional[float] = None
        self.pdl: Optional[float] = None
        self.reset_day()

    # ------------------------------------------------------------------ day state
    def reset_day(self):
        """Intraday state only; PDH/PDL, VIX and the expiry flag are set by main.py."""
        self.day_open: Optional[float] = None
        self.day_high: Optional[float] = None
        self.day_low: Optional[float] = None
        self.last_extreme_ts: Optional[datetime] = None
        self.orb_high: Optional[float] = None
        self.orb_low: Optional[float] = None
        self.orb_established = False
        self.vwap: Optional[float] = None
        self.vw_above = 0                     # 1m closes above VWAP today
        self.vw_total = 0                     # 1m closes with a known VWAP
        self.candles_1m: List[Dict] = []
        self.candles_5m: List[Dict] = []
        self._cur_5m: Optional[Dict] = None
        self.dirs_traded: set = set()         # "CE" / "PE" already signalled today
        self.current_regime = "ESTABLISHING_RANGE"
        self.last_decision = "Waiting for 10:00 opening range."
        self._session_date = None

    def set_previous_day(self, pdh: float, pdl: float):
        self.pdh, self.pdl = float(pdh), float(pdl)

    def set_vwap(self, vwap: Optional[float]):
        if vwap and vwap > 0:
            self.vwap = float(vwap)

    def set_vix(self, vix: Optional[float]):
        if vix and vix > 0:
            self.india_vix = float(vix)

    def load_today_candles(self, candles: List[Dict], vwap_by_ts: Optional[Dict] = None):
        """Replay today's real 1-min candles after a (re)start, without emitting signals."""
        for c in candles:
            if vwap_by_ts and c["timestamp"] in vwap_by_ts:
                self.set_vwap(vwap_by_ts[c["timestamp"]])
            self._ingest(c)
        self.current_regime = self._regime()
        if self.orb_established:
            self.last_decision = f"Regime {self.current_regime}: waiting for a closed 5m setup."

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _orb_end() -> time:
        return (datetime(2000, 1, 1, 9, 15) + timedelta(minutes=Config.ORB_PERIOD_MINUTES)).time()

    def _idm(self, spot: float) -> float:
        """Implied day move (1 sigma) from India VIX; 0 when VIX is unknown."""
        return spot * (self.india_vix or 0) / 100.0 / math.sqrt(252)

    def buy_span_limit(self, spot: float) -> float:
        return max(Config.BUY_MAX_ORB_SPAN_PTS, Config.BUY_ORB_SPAN_IDM_MULT * self._idm(spot))

    def vwap_trend_share(self, up: bool) -> Optional[float]:
        """Share of today's 1m closes above VWAP (up=True) or below it (up=False)."""
        if not self.vw_total:
            return None
        above = self.vw_above / self.vw_total
        return above if up else 1 - above

    def _regime(self) -> str:
        if not self.orb_established or not self.candles_5m:
            return "ESTABLISHING_RANGE"
        last = self.candles_5m[-1]["close"]
        if last > self.orb_high:
            return "TRENDING_BULLISH"
        if last < self.orb_low:
            return "TRENDING_BEARISH"
        return "INSIDE_RANGE"

    # ------------------------------------------------------------------ candle ingest
    def _ingest(self, candle: Dict) -> Optional[Dict]:
        """Adds one closed 1-min candle. Returns the 5-min candle it completed, if any."""
        ts = _naive(candle["timestamp"])
        if ts.weekday() >= 5 or not (SESSION_OPEN <= ts.time() < SESSION_CLOSE):
            return None
        if self._session_date != ts.date():
            self.reset_day()
            self._session_date = ts.date()
        c = {"timestamp": ts, "open": float(candle["open"]), "high": float(candle["high"]),
             "low": float(candle["low"]), "close": float(candle["close"]),
             "volume": float(candle.get("volume", 0) or 0)}
        self.candles_1m.append(c)
        if self.day_open is None:
            self.day_open = c["open"]
        if self.vwap:
            self.vw_total += 1
            self.vw_above += c["close"] > self.vwap
        if self.day_high is None or c["high"] > self.day_high:
            self.day_high, self.last_extreme_ts = c["high"], ts
        if self.day_low is None or c["low"] < self.day_low:
            self.day_low, self.last_extreme_ts = c["low"], ts

        if ts.time() < self._orb_end():                                   # opening range
            self.orb_high = c["high"] if self.orb_high is None else max(self.orb_high, c["high"])
            self.orb_low = c["low"] if self.orb_low is None else min(self.orb_low, c["low"])
        elif not self.orb_established and self.orb_high is not None:
            self.orb_established = True
            logger.info(f"📍 ORB locked: {self.orb_low:.1f} - {self.orb_high:.1f} "
                        f"(span {self.orb_high - self.orb_low:.1f} pts)")

        tf = Config.BUY_SIGNAL_TF_MIN                                     # 5-minute aggregation
        bucket = ts.replace(minute=(ts.minute // tf) * tf, second=0, microsecond=0)
        if self._cur_5m is None or self._cur_5m["timestamp"] != bucket:
            self._cur_5m = dict(c, timestamp=bucket)
        else:
            b = self._cur_5m
            b["high"], b["low"], b["close"] = max(b["high"], c["high"]), min(b["low"], c["low"]), c["close"]
            b["volume"] += c["volume"]
        if ts.minute % tf == tf - 1:                                      # last minute of the bucket
            closed, self._cur_5m = dict(self._cur_5m), None
            self.candles_5m.append(closed)
            return closed
        return None

    # ------------------------------------------------------------------ signals
    def process_candle(self, candle: Dict, strategy_mode: str = Config.DEFAULT_STRATEGY_MODE) -> Optional[Dict]:
        """Feed every closed 1-min candle. Returns a signal dict or None."""
        bar5 = self._ingest(candle)
        if bar5 is None or not self.orb_established:
            return None
        close_t = (bar5["timestamp"] + timedelta(minutes=Config.BUY_SIGNAL_TF_MIN)).time()
        self.current_regime = self._regime()
        if strategy_mode in ("HYBRID", "BUY_ONLY"):
            sig = self._buy_signal(bar5, close_t)
            if sig:
                return sig
        if strategy_mode in ("HYBRID", "SELL_ONLY") and Config.SELL_MODE != "OFF":
            return self._sell_signal(bar5, close_t)
        return None

    def _buy_signal(self, bar: Dict, t: time) -> Optional[Dict]:
        if not (Config.BUY_ENTRY_START <= t <= Config.BUY_ENTRY_END):
            return None
        span = self.orb_high - self.orb_low
        limit = self.buy_span_limit(bar["close"])
        if span > limit:
            self.last_decision = f"Buy skipped: ORB span {span:.0f} > {limit:.0f} pts limit (move already done)."
            return None
        close, rng = bar["close"], bar["high"] - bar["low"]
        pos_in_bar = (close - bar["low"]) / rng if rng > 0 else 0.5
        fresh_limit = max(30.0, 0.5 * span)
        strength = Config.BUY_BAR_CLOSE_STRENGTH
        for opt in ("CE", "PE"):
            if opt in self.dirs_traded:
                continue
            up = opt == "CE"
            edge = self.orb_high if up else self.orb_low
            if not (close > edge + 2 if up else close < edge - 2):
                continue
            if self.vwap is not None and not (close > self.vwap if up else close < self.vwap):
                self.last_decision = f"{opt} skipped: price on the wrong side of VWAP {self.vwap:.0f}."
                continue
            if abs(close - edge) > fresh_limit:
                self.last_decision = f"{opt} skipped: breakout too extended from ORB (chasing)."
                continue
            if not (pos_in_bar >= strength if up else pos_in_bar <= 1 - strength):
                self.last_decision = f"{opt} setup forming: breakout bar close not strong enough."
                continue
            if up and self.pdh and 0 < self.pdh - close < Config.BUY_PDH_PDL_BUFFER_PTS:
                self.last_decision = f"CE skipped: PDH {self.pdh:.0f} just {self.pdh - close:.0f} pts above."
                continue
            if not up and self.pdl and 0 < close - self.pdl < Config.BUY_PDH_PDL_BUFFER_PTS:
                self.last_decision = f"PE skipped: PDL {self.pdl:.0f} just {close - self.pdl:.0f} pts below."
                continue
            share = self.vwap_trend_share(up)
            if share is not None and share < Config.BUY_VWAP_TREND_MIN:
                self.last_decision = (f"{opt} skipped: not a trend day - only {share:.0%} of closes "
                                      f"{'above' if up else 'below'} VWAP (need {Config.BUY_VWAP_TREND_MIN:.0%}).")
                continue
            vw = self.vwap or edge
            invalidation = (max(edge, vw) - Config.BUY_SPOT_SL_BUFFER_PTS) if up else \
                           (min(edge, vw) + Config.BUY_SPOT_SL_BUFFER_PTS)
            self.dirs_traded.add(opt)
            self.last_decision = f"BUY {opt}: 5m close {close:.0f} beyond ORB {edge:.0f}, VWAP side, trend-day {share or 0:.0%}."
            return {"signal": f"BUY_{opt}", "strategy": "VWAP_TREND_ORB_BREAKOUT", "spot_entry": close,
                    "spot_sl": round(invalidation, 2), "regime": "TRENDING_BULLISH" if up else "TRENDING_BEARISH",
                    "timestamp": bar["timestamp"]}
        return None

    def _sell_signal(self, bar: Dict, t: time) -> Optional[Dict]:
        if Config.SELL_MODE != "EXPIRY_SPREAD" or not self.is_expiry_day:
            return None
        if not (Config.SELL_ENTRY_START <= t <= Config.SELL_ENTRY_END):
            return None
        if self.india_vix and self.india_vix > Config.MAX_INDIA_VIX_FOR_SELLING:
            self.last_decision = f"Sell skipped: India VIX {self.india_vix:.1f} > {Config.MAX_INDIA_VIX_FOR_SELLING}."
            return None
        close, idm = bar["close"], self._idm(bar["close"])
        now = bar["timestamp"] + timedelta(minutes=Config.BUY_SIGNAL_TF_MIN)
        quiet = self.last_extreme_ts is not None and \
            self.last_extreme_ts <= now - timedelta(minutes=Config.SELL_QUIET_MIN)
        if not quiet or self.vwap is None or idm <= 0 or (self.day_high - self.day_low) > idm:
            return None
        buf = max(Config.SELL_SPREAD_BUF_IDM * idm, 30)
        if close > self.vwap:
            structure, short = "BULL_PUT_SPREAD", int(math.floor((self.day_low - buf) / 50) * 50)
        else:
            structure, short = "BEAR_CALL_SPREAD", int(math.ceil((self.day_high + buf) / 50) * 50)
        self.last_decision = f"SELL {structure} short {short}: quiet expiry day, beyond the day extreme."
        return {"signal": "HEDGED_SELLING", "structure": structure, "short_strike": short,
                "strategy": "EXPIRY_DAY_CREDIT_SPREAD", "spot_entry": close, "regime": "INSIDE_RANGE",
                "timestamp": bar["timestamp"]}
