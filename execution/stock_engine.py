"""
===============================================================================
STOCK INTRADAY ENGINE  -  Scanner -> Watchlist -> 5m signals -> MIS execution
===============================================================================
09:31  SCAN  : F&O stock universe (~200 liquid names) -> FULL quotes
               -> price & turnover filter -> top N gainers / top N losers
               -> daily candles: PDH, PDL, 10-day avg volume -> RVOL
               -> pick best STOCK_PICKS_PER_SIDE gainers (LONG) + losers (SHORT)
LOOP         : every STOCK_POLL_SECONDS one batched FULL quote for the watchlist
               (ltp + exchange VWAP + cumulative volume) -> own 5m candles
               -> entries on closed 5m bars (strategy/stock_intraday.py)
               -> tick-level SL / partial / trail / target / 14:45 square-off
===============================================================================
"""
import asyncio
import logging
import threading
import time as _time
from datetime import datetime, timedelta, time, date
from typing import Dict, List, Optional, Callable
from config import Config
from execution.risk_ledger import get_ledger
from strategy.stock_intraday import (StockSetup, evaluate_entry, position_qty,
                                     manage_position, equity_charges, EST_STOCK_CHARGES)

logger = logging.getLogger("StockIntraday")


# Approx. NSE intraday cumulative-volume curve (U-shaped day: heavy open & close).
# Linear time-fraction would massively overstate RVOL right after the open.
_VOL_CURVE = [(0, 0.0), (15, 0.10), (60, 0.25), (120, 0.40), (240, 0.65), (330, 0.85), (375, 1.0)]


def _volume_fraction(minutes: float) -> float:
    for (x0, y0), (x1, y1) in zip(_VOL_CURVE, _VOL_CURVE[1:]):
        if minutes <= x1:
            return y0 + (y1 - y0) * (minutes - x0) / (x1 - x0)
    return 1.0


class StockIntradayEngine:
    def __init__(self, connector, instruments, mode_getter: Callable[[], str],
                 risk_reserve: Callable[[], float] = lambda: 0.0):
        """risk_reserve(): ₹ of risk room to leave free for the (stronger) options engine."""
        self.risk_reserve = risk_reserve
        self.conn = connector
        self.instruments = instruments
        self.mode_getter = mode_getter
        self.ledger = get_ledger()
        self.enabled = True
        self.is_paused = False
        self.watchlist: Dict[str, StockSetup] = {}
        self.positions: Dict[str, Dict] = {}
        self.closed_trades: List[Dict] = []
        self.trades_today = self.ledger.entries_today("STOCKS")     # restart-safe
        self.scan_date: Optional[date] = None
        self.scan_log: str = "Scanner waiting for 09:31."
        self.last_quotes: Dict[str, dict] = {}
        self._live_bar: Dict[str, Dict] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # SCANNER
    # ------------------------------------------------------------------
    def run_scan(self, now: Optional[datetime] = None) -> Dict[str, StockSetup]:
        now = now or datetime.now()
        if not self.conn:
            self.scan_log = "Scanner needs Angel One connection (no market data)."
            logger.warning(self.scan_log)
            self.scan_date = now.date()            # don't retry every 5 s
            return {}
        universe = self.instruments.fno_stock_universe()
        by_token = {u["token"]: u for u in universe}
        quotes = self.conn.get_quotes({"NSE": list(by_token)}, mode="FULL")
        rows = []
        for tok, q in quotes.items():
            ltp = float(q.get("ltp") or 0)
            vol = float(q.get("tradeVolume") or 0)
            avgp = float(q.get("avgPrice") or ltp)
            if not (Config.STOCK_MIN_PRICE <= ltp <= Config.STOCK_MAX_PRICE):
                continue
            if abs(float(q.get("percentChange") or 0)) > Config.STOCK_MAX_ABS_PCT_CHANGE:
                continue
            if self._near_circuit(q):
                continue
            turnover_cr = vol * avgp / 1e7
            if turnover_cr < Config.STOCK_MIN_TURNOVER_CR:
                continue
            rows.append({"u": by_token[tok], "ltp": ltp, "vol": vol,
                         "pct": float(q.get("percentChange") or 0), "turnover_cr": turnover_cr})
        gainers = sorted([r for r in rows if r["pct"] > 0], key=lambda r: -r["pct"])[:Config.STOCK_SCAN_TOP_N]
        losers = sorted([r for r in rows if r["pct"] < 0], key=lambda r: r["pct"])[:Config.STOCK_SCAN_TOP_N]

        session_start = now.replace(hour=9, minute=15, second=0, microsecond=0)
        elapsed = max((now - session_start).total_seconds() / 60.0, 15.0)
        frac = _volume_fraction(elapsed)

        def enrich(r, side) -> Optional[StockSetup]:
            u = r["u"]
            daily = self.conn.get_candles("NSE", u["token"], "ONE_DAY", now - timedelta(days=20), now)
            hist = [d for d in daily if d["timestamp"].date() < now.date()]
            if len(hist) < 5:
                return None
            avg_vol = sum(d["volume"] for d in hist[-10:]) / len(hist[-10:])
            rvol = r["vol"] / max(avg_vol * frac, 1.0)
            return StockSetup(name=u["name"], token=u["token"], symbol=u["symbol"], side=side,
                              pdh=hist[-1]["high"], pdl=hist[-1]["low"], orb_high=0.0, orb_low=0.0,
                              pct_change=r["pct"], rvol=round(rvol, 2), turnover_cr=round(r["turnover_cr"], 1))

        picks: Dict[str, StockSetup] = {}
        for side, cands in (("LONG", gainers), ("SHORT", losers)):
            enriched = [s for s in (enrich(r, side) for r in cands) if s and s.rvol >= Config.STOCK_MIN_RVOL]
            enriched.sort(key=lambda s: -s.rvol)
            for s in enriched[:Config.STOCK_PICKS_PER_SIDE]:
                picks[s.token] = s

        # 15-min ORB + seed today's 5m bars
        for s in picks.values():
            bars = self.conn.get_candles("NSE", s.token, "FIVE_MINUTE", session_start, now)
            cur_bucket = self._bucket(now)
            bars = [b for b in bars if b["timestamp"] < cur_bucket]
            first3 = [b for b in bars if b["timestamp"] < session_start + timedelta(minutes=15)]
            if not first3:
                continue
            if any(b["high"] == b["low"] and b["volume"] > 0 for b in bars[1:]):
                s.orb_high = 0.0          # frozen (circuit-like) bar today -> drop
                continue
            s.orb_high = max(b["high"] for b in first3)
            s.orb_low = min(b["low"] for b in first3)
            s.bars_5m = bars

        picks = {k: v for k, v in picks.items() if v.orb_high > 0}
        self.scan_date = now.date()
        self.scan_log = (f"{now:%H:%M} scan: {len(rows)} liquid of {len(universe)} | "
                         f"LONG: {', '.join(s.name for s in picks.values() if s.side == 'LONG') or '-'} | "
                         f"SHORT: {', '.join(s.name for s in picks.values() if s.side == 'SHORT') or '-'}")
        logger.info("🔎 " + self.scan_log)
        with self._lock:
            self.watchlist = picks
            self._live_bar = {}
        return picks

    @staticmethod
    def _near_circuit(q: dict) -> bool:
        ltp = float(q.get("ltp") or 0)
        up, lo = float(q.get("upperCircuit") or 0), float(q.get("lowerCircuit") or 0)
        buf = Config.STOCK_CIRCUIT_BUFFER_PCT / 100.0
        return ltp > 0 and ((up > 0 and ltp >= up * (1 - buf)) or (lo > 0 and ltp <= lo * (1 + buf)))

    # ------------------------------------------------------------------
    # BAR BUILDING
    # ------------------------------------------------------------------
    @staticmethod
    def _bucket(ts: datetime) -> datetime:
        tf = Config.STOCK_SIGNAL_TF_MIN
        return ts.replace(minute=(ts.minute // tf) * tf, second=0, microsecond=0)

    def on_quote(self, s: StockSetup, ltp: float, cum_vol: float, vwap: float, now: datetime):
        """Feed one polled quote; evaluates entry when a 5m bar closes."""
        if vwap > 0:
            s.vw_total += 1
            s.vw_above += ltp > vwap
        b = self._bucket(now)
        lb = self._live_bar.get(s.token)
        if lb is None:
            self._live_bar[s.token] = {"timestamp": b, "open": ltp, "high": ltp, "low": ltp, "close": ltp,
                                       "volume": 0.0, "_v0": cum_vol, "partial": True}
            return
        if lb["timestamp"] == b:
            lb["high"], lb["low"], lb["close"] = max(lb["high"], ltp), min(lb["low"], ltp), ltp
            lb["volume"] = max(cum_vol - lb["_v0"], 0.0)
            return
        closed = {k: v for k, v in lb.items() if not k.startswith("_")}
        self._live_bar[s.token] = {"timestamp": b, "open": ltp, "high": ltp, "low": ltp, "close": ltp,
                                   "volume": 0.0, "_v0": cum_vol, "partial": False}
        if closed.pop("partial"):
            return                      # first bar after start had unknown starting volume
        s.bars_5m.append(closed)
        close_t = (closed["timestamp"] + timedelta(minutes=Config.STOCK_SIGNAL_TF_MIN)).time()
        sig = evaluate_entry(s, closed, vwap, close_t)
        if sig and self._near_circuit(self.last_quotes.get(s.token, {})):
            s.note = "Signal skipped: price near circuit limit"
            sig = None
        if sig:
            self._enter(s, sig, ltp)

    # ------------------------------------------------------------------
    # EXECUTION
    # ------------------------------------------------------------------
    def _capital_free(self) -> float:
        used = sum(p["entry"] * p["qty"] / Config.STOCK_MIS_LEVERAGE for p in self.positions.values())
        return max(Config.CAPITAL_STOCKS_MIS - used, 0.0)

    @property
    def daily_net(self) -> float:
        """Realized stock P&L today (from the shared, restart-safe ledger)."""
        return self.ledger.daily_net.get("STOCKS", 0.0)

    def can_enter(self, new_risk: float = 0.0) -> bool:
        return (self.enabled and not self.is_paused and self.ledger.can_trade(
                    est_charges=EST_STOCK_CHARGES + Config.STOCK_CHARGE_RESERVE_FOR_OPTIONS,
                    new_risk=new_risk, engine="STOCKS")
                and len(self.positions) < Config.STOCK_MAX_OPEN_POSITIONS
                and self.trades_today < Config.STOCK_MAX_TRADES_PER_DAY
                and self.daily_net > -Config.STOCK_MAX_DAILY_LOSS_INR)

    def _live(self) -> bool:
        return self.mode_getter() == "LIVE_TRADING" and self.conn is not None

    def _order(self, s: StockSetup, qty: int, is_buy: bool) -> Optional[float]:
        if not self._live():
            return None
        r = self.conn.place_order("NSE", s.symbol, s.token, qty, is_buy, producttype="INTRADAY")
        if r.get("partial") or r.get("unknown"):
            self.is_paused = True
            self.ledger.global_halt = True
            logger.critical(f"🚨 {s.symbol}: fill partial/unknown — ALL trading HALTED, check the Angel One app!")
        if not r.get("ok"):
            logger.error(f"❌ LIVE {'BUY' if is_buy else 'SELL'} {s.symbol} x{qty} failed: {r.get('status')} {r.get('message')}")
            return -1.0
        return float(r.get("avg_price") or 0) or None

    def _enter(self, s: StockSetup, sig: Dict, ltp: float):
        with self._lock:
            s.status = "SIGNAL"
            s.note = sig["reason"]
            if not self.can_enter():
                s.note = "Signal skipped: risk limits / max positions"
                return
            qty = position_qty(sig["entry"], sig["risk"], self._capital_free())
            if qty < 1:
                s.note = "Signal skipped: qty < 1 for risk budget / margin"
                return
            worst = sig["risk"] * qty + EST_STOCK_CHARGES
            reserve = self.risk_reserve()
            if not self.can_enter(new_risk=worst + reserve):
                s.note = (f"Signal skipped: risk room (needs ₹{worst:.0f}"
                          + (f" + ₹{reserve:.0f} kept for options" if reserve else "") + ")")
                return
            fill = self._order(s, qty, is_buy=(sig["side"] == "LONG"))
            if fill == -1.0:
                return
            entry = fill or ltp
            shift = entry - sig["entry"]
            self.positions[s.token] = {
                "name": s.name, "symbol": s.symbol, "token": s.token, "side": sig["side"], "qty": qty,
                "orig_qty": qty, "entry": round(entry, 2), "sl": round(sig["sl"] + shift, 2),
                "target": round(sig["target"] + shift, 2) if sig["target"] else None, "risk": sig["risk"], "ltp": entry,
                "unrealized_pnl": 0.0, "booked_pnl": 0.0, "booked_charges": 0.0, "partial_done": False,
                "entry_time": getattr(self, "_now", datetime.now()).strftime("%H:%M:%S"), "reason": sig["reason"],
            }
            self.ledger.register_open(f"STK:{s.token}", "STOCKS", worst)
            s.traded_today = True
            s.status = "IN_TRADE"
            self.trades_today += 1
            logger.info(f"📈 [STOCK {sig['side']}] {s.name} x{qty} @ {entry:.2f} | SL {sig['sl']:.2f} | "
                        f"TGT {sig['target'] or 'trail'} | {sig['reason']}")

    def _exit(self, token: str, qty: int, ltp: float, reason: str, final: bool):
        p = self.positions[token]
        s = self.watchlist.get(token)
        fill = self._order(s, qty, is_buy=(p["side"] == "SHORT")) if s else None
        if fill == -1.0:
            fill = self._order(s, qty, is_buy=(p["side"] == "SHORT"))
            if fill == -1.0:
                logger.critical(f"🚨 STOCK EXIT FAILED {p['symbol']} — CLOSE MANUALLY! Stock engine paused.")
                self.is_paused = True
                return
        px = fill or ltp
        long = p["side"] == "LONG"
        gross = ((px - p["entry"]) if long else (p["entry"] - px)) * qty
        buy_p, sell_p = (p["entry"], px) if long else (px, p["entry"])
        ch = equity_charges(qty, buy_p, sell_p)
        net = self.ledger.record("STOCKS", self.mode_getter(), p["symbol"], "STOCK_MIS", p["side"], qty,
                                 p["entry"], px, gross, ch, reason)
        p["booked_pnl"] += gross
        p["booked_charges"] += ch
        self.closed_trades.append({"order_id": f"EQ_{int(_time.time())}", "symbol": p["name"], "type": f"STOCK_{p['side']}",
                                   "qty": qty, "entry_p": p["entry"], "exit_p": round(px, 2), "net_pnl": net,
                                   "net_realized_cash": net, "entry_time": p["entry_time"], "exit_time": getattr(self, "_now", datetime.now()).strftime("%H:%M:%S"),
                                   "reason": reason})
        logger.info(f"📕 [STOCK EXIT] {p['name']} {qty} @ {px:.2f} | {reason} | net ₹{net:+.2f}")
        if final:
            del self.positions[token]
            self.ledger.release(f"STK:{token}")
            if s:
                s.status = "DONE"
        else:
            p["qty"] -= qty
            p["partial_done"] = True
            p["sl"] = p["entry"]                    # risk-free runner (C2C)
            self.ledger.register_open(f"STK:{token}", "STOCKS", EST_STOCK_CHARGES)

    def manage(self, token: str, ltp: float, vwap: float, now: datetime):
        with self._lock:
            p = self.positions.get(token)
            if not p:
                return
            r = manage_position(p, ltp, vwap, now.time())
            if r == "PARTIAL":
                self._exit(token, p["qty"] // 2, ltp, "PARTIAL_1R", final=False)
            elif r:
                self._exit(token, p["qty"], ltp, r, final=True)

    def square_off_all(self, reason: str = "MANUAL_SQUAREOFF"):
        with self._lock:
            for tok in list(self.positions):
                p = self.positions[tok]
                self._exit(tok, p["qty"], p.get("ltp", p["entry"]), reason, final=True)

    # ------------------------------------------------------------------
    # MAIN LOOP
    # ------------------------------------------------------------------
    def _new_day(self, today: date):
        self.watchlist, self.positions, self._live_bar = {}, {}, {}
        self.closed_trades = []
        self.trades_today = self.ledger.entries_today("STOCKS")
        self.scan_date = None
        self.scan_log = "Scanner waiting for 09:31."
        self._day = today

    def poll_once(self, now: Optional[datetime] = None):
        now = now or datetime.now()
        self._now = now
        if getattr(self, "_day", None) != now.date():
            self._new_day(now.date())
        if now.weekday() >= 5 or not (Config.STOCK_SCAN_TIME <= now.time() <= time(15, 20)):
            return
        if self.scan_date != now.date() and now.time() <= Config.STOCK_ENTRY_END:
            self.run_scan(now)
        if not self.watchlist and not self.positions:
            return
        tokens = list(set(self.watchlist) | set(self.positions))
        quotes = self.conn.get_quotes({"NSE": tokens}, mode="FULL") if self.conn else {}
        self.last_quotes = quotes
        for tok in tokens:
            q = quotes.get(tok)
            if not q:
                continue
            ltp = float(q.get("ltp") or 0)
            if ltp <= 0:
                continue
            vwap = float(q.get("avgPrice") or 0)
            if tok in self.positions:
                self.manage(tok, ltp, vwap, now)
            s = self.watchlist.get(tok)
            if s and not s.traded_today:
                self.on_quote(s, ltp, float(q.get("tradeVolume") or 0), vwap, now)

    async def run(self):
        logger.info("📊 Stock intraday engine online (scan 09:31, entries till "
                    f"{Config.STOCK_ENTRY_END:%H:%M}, square-off {Config.STOCK_SQUAREOFF_TIME:%H:%M}).")
        while True:
            try:
                await asyncio.to_thread(self.poll_once)
            except Exception as e:
                logger.error(f"Stock engine loop error: {e}", exc_info=True)
            await asyncio.sleep(Config.STOCK_POLL_SECONDS)

    # ------------------------------------------------------------------
    def get_state(self) -> dict:
        with self._lock:
            wl = []
            for s in self.watchlist.values():
                q = self.last_quotes.get(s.token, {})
                wl.append({"name": s.name, "side": s.side, "pct": round(s.pct_change, 2), "rvol": s.rvol,
                           "ltp": q.get("ltp"), "vwap": q.get("avgPrice"), "pdh": s.pdh, "pdl": s.pdl,
                           "orb_high": s.orb_high, "orb_low": s.orb_low, "status": s.status, "note": s.note})
            unreal = sum((p["ltp"] - p["entry"]) * p["qty"] * (1 if p["side"] == "LONG" else -1)
                         for p in self.positions.values())
            return {"enabled": self.enabled, "paused": self.is_paused, "scan_log": self.scan_log,
                    "watchlist": wl, "positions": list(self.positions.values()), "closed_trades": self.closed_trades,
                    "daily_net": round(self.daily_net, 2), "unrealized": round(unreal, 2),
                    "trades_today": self.trades_today, "capital_free": round(self._capital_free(), 0)}
