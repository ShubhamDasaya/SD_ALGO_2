"""
===============================================================================
OPTION-CHAIN OI FLOW  +  FII POSITIONING   (institutional context)
===============================================================================
Live (every 5 min): NIFTY ATM ± N strikes, CE & PE -> OI + premium vs the 09:20
baseline snapshot:
    CE OI up   & CE premium down  -> CALL WRITING    (bearish / resistance)
    CE OI down & CE premium up    -> CALL UNWINDING  (bullish, writers exiting)
    PE OI up   & PE premium down  -> PUT WRITING     (bullish / support)
    PE OI down & PE premium up    -> PUT UNWINDING   (bearish, writers exiting)
  bias = BULLISH (put writing / call unwinding dominate) | BEARISH | NEUTRAL
  walls = strike with max CE OI (resistance) and max PE OI (support), PCR.

Daily: NSE participant-wise OI (previous session) -> FII index futures net
position, its change and long/short ratio.

NOTE: historical option-chain OI was not available to backtest this, so by
default it is CONTEXT ONLY (Config.OI_FILTER_MODE = "OFF") and is recorded
with every trade so its value can be measured during paper trading.
===============================================================================
"""
import os
import csv
import logging
from datetime import datetime, date, timedelta, time
from typing import Dict, Optional
from config import Config

logger = logging.getLogger("OIFlow")
HISTORY_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "oi_history")


class OIFlow:
    def __init__(self, connector, instruments, strikes_each_side: int = 5):
        self.conn, self.inst, self.n = connector, instruments, strikes_each_side
        self.baseline: Dict[str, dict] = {}
        self.base_day: Optional[date] = None
        self.state: dict = {"bias": "NEUTRAL", "note": "OI flow waiting for 09:20 baseline."}
        self.fii: dict = {}

    # ------------------------------------------------------------------
    def _chain_tokens(self, spot: float):
        atm = int(round(spot / 50) * 50)
        out = {}
        for k in range(atm - 50 * self.n, atm + 50 * self.n + 1, 50):
            for t in ("CE", "PE"):
                c = self.inst.get_option(k, t) if self.inst else None
                if c:
                    out[c["token"]] = (k, t)
        return out

    def refresh(self, spot: float, now: Optional[datetime] = None) -> dict:
        now = now or datetime.now()
        if not self.conn or not spot:
            return self.state
        toks = self._chain_tokens(spot)
        q = self.conn.get_quotes({"NFO": list(toks)}, mode="FULL")
        snap = {}
        for tok, (k, t) in toks.items():
            x = q.get(tok)
            if x:
                snap[tok] = {"k": k, "t": t, "oi": float(x.get("opnInterest") or 0), "ltp": float(x.get("ltp") or 0)}
        if not snap:
            return self.state
        self._record(now, spot, snap)
        if self.base_day != now.date() and now.time() >= time(9, 20):
            self.baseline, self.base_day = dict(snap), now.date()
        writing = {"CALL_WRITING": 0.0, "CALL_UNWINDING": 0.0, "PUT_WRITING": 0.0, "PUT_UNWINDING": 0.0}
        for tok, s in snap.items():
            b = self.baseline.get(tok)
            if not b or b["oi"] <= 0:
                continue
            d_oi, d_px = s["oi"] - b["oi"], s["ltp"] - b["ltp"]
            if s["t"] == "CE":
                if d_oi > 0 and d_px < 0:
                    writing["CALL_WRITING"] += d_oi
                elif d_oi < 0 and d_px > 0:
                    writing["CALL_UNWINDING"] += -d_oi
            else:
                if d_oi > 0 and d_px < 0:
                    writing["PUT_WRITING"] += d_oi
                elif d_oi < 0 and d_px > 0:
                    writing["PUT_UNWINDING"] += -d_oi
        bull = writing["PUT_WRITING"] + writing["CALL_UNWINDING"]
        bear = writing["CALL_WRITING"] + writing["PUT_UNWINDING"]
        tot = bull + bear
        bias = "NEUTRAL"
        if tot > 0 and bull / tot >= 0.6:
            bias = "BULLISH"
        elif tot > 0 and bear / tot >= 0.6:
            bias = "BEARISH"
        ce = [s for s in snap.values() if s["t"] == "CE"]
        pe = [s for s in snap.values() if s["t"] == "PE"]
        ce_oi, pe_oi = sum(s["oi"] for s in ce), sum(s["oi"] for s in pe)
        self.state = {
            "time": now.strftime("%H:%M"), "bias": bias,
            "bull_flow": round(bull), "bear_flow": round(bear), "flows": {k: round(v) for k, v in writing.items()},
            "call_wall": max(ce, key=lambda s: s["oi"])["k"] if ce else None,
            "put_wall": max(pe, key=lambda s: s["oi"])["k"] if pe else None,
            "pcr": round(pe_oi / ce_oi, 2) if ce_oi else None,
            "note": f"{bias}: put-writing+call-unwinding {bull:,.0f} vs call-writing+put-unwinding {bear:,.0f} (since 09:20)",
        }
        return self.state

    @staticmethod
    def _record(now: datetime, spot: float, snap: dict):
        """Own option-chain history (not available from the broker) for future OI backtests."""
        if not (time(9, 15) <= now.time() <= time(15, 30)) or now.weekday() >= 5:
            return
        try:
            os.makedirs(HISTORY_DIR, exist_ok=True)
            path = os.path.join(HISTORY_DIR, f"{now:%Y-%m-%d}.csv")
            new = not os.path.exists(path)
            with open(path, "a", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(["time", "spot", "strike", "type", "oi", "ltp"])
                for s in snap.values():
                    w.writerow([now.strftime("%H:%M"), round(spot, 2), s["k"], s["t"], int(s["oi"]), s["ltp"]])
        except Exception as e:
            logger.debug(f"OI history write: {e}")

    def confirms(self, opt_type: str) -> bool:
        """CONFIRM mode: block a buy only when OI flow clearly points the other way."""
        if Config.OI_FILTER_MODE != "CONFIRM":
            return True
        b = self.state.get("bias", "NEUTRAL")
        return not ((opt_type == "CE" and b == "BEARISH") or (opt_type == "PE" and b == "BULLISH"))

    # ------------------------------------------------------------------
    def load_fii(self, today: Optional[date] = None):
        from backtest.data_loader import fetch_participant_oi
        today = today or date.today()
        files = []
        d = today - timedelta(days=1)
        while len(files) < 2 and d > today - timedelta(days=10):
            p = fetch_participant_oi(d)
            if p:
                files.append((d, p))
            d -= timedelta(days=1)
        if not files:
            self.fii = {"note": "NSE participant OI not available"}
            return self.fii
        (d1, p1) = files[0]
        f = p1["FII"]
        net = f["Future Index Long"] - f["Future Index Short"]
        ls = f["Future Index Long"] / max(f["Future Index Short"], 1)
        ch = None
        if len(files) > 1:
            f0 = files[1][1]["FII"]
            ch = net - (f0["Future Index Long"] - f0["Future Index Short"])
        self.fii = {"as_of": str(d1), "index_fut_net": int(net), "net_change": int(ch) if ch is not None else None,
                    "long_short_ratio": round(ls, 2),
                    "bias": "BULLISH" if (ch or 0) > 0 else "BEARISH" if (ch or 0) < 0 else "NEUTRAL",
                    "note": f"FII index futures net {net:+,.0f} contracts (chg {ch:+,.0f}), L/S {ls:.2f} as of {d1}"
                    if ch is not None else f"FII index futures net {net:+,.0f}, L/S {ls:.2f} as of {d1}"}
        logger.info("🏦 " + self.fii["note"])
        return self.fii
