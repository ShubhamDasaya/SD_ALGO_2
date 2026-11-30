"""
===============================================================================
ENGINE 2 - WEEKLY TREND CREDIT SPREAD  (positional, held overnight to expiry)
===============================================================================
Backtest (backtest/positional_lab.py, 3 months): Wednesday entry, 200-pt wing,
profit ladder, stop 0.7x credit -> +₹12,399, 93% win, worst trade -₹1,855.

ENTRY  (14:30-15:00 on the day the next expiry is SELL_WEEKLY_ENTRY_DTE=6 days away -
        Wednesday for today's Tuesday expiry; follows any expiry-day change; one spread at a time)
    NIFTY above its 20-day average -> BULL PUT spread, below -> BEAR CALL spread
    short strike = spot ∓ 0.8 x expected move to next expiry (EM = spot x VIX x sqrt(T)),
    wing 200 pts further out (ALWAYS bought first), credit >= SELL_WEEKLY_MIN_CREDIT
EXIT   (checked every minute + every 10 s)
    stop      : loss >= min(0.7 x credit, SELL_WEEKLY_MAX_LOSS_INR)
    ladder    : +30% of credit -> stop -50% · +45% -> break-even · +60% -> +30% locked
    target    : 85% of credit
    expiry day: closed at SELL_WEEKLY_EXPIRY_EXIT (never left to exercise)
SAFETY
    * position saved to data/positions/weekly_spread.json -> survives restarts / nights
    * PAPER only unless Config.SELL_WEEKLY_ALLOW_LIVE (enable only after a LIVE pilot)
    * LIVE: CARRYFORWARD product, wing first, any failed leg unwound short-first,
      unwind failure / unknown fill = whole bot HALTED
    * own risk budget in the ledger ("SELLING"); counts toward the monthly cap
    * missing quotes never trigger an exit (last real prices are kept)
===============================================================================
"""
import os
import json
import math
import logging
import threading
from datetime import datetime, date, time, timedelta
from typing import Callable, Dict, List, Optional

from config import Config
from execution.order_manager import OrderManager

logger = logging.getLogger("WeeklySpread")
DEFAULT_STATE_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "positions",
                                  "weekly_spread.json")
STATE_FILE = DEFAULT_STATE_FILE
USE_MONGODB = getattr(Config, "USE_MONGODB", True)
ENGINE = "SELLING"


class WeeklySpreadEngine:
    def __init__(self, connector, instruments, ledger, mode_getter: Callable[[], str]):
        self.conn, self.inst, self.ledger, self.mode_getter = connector, instruments, ledger, mode_getter
        self.position: Optional[Dict] = None
        self.daily_closes: List[float] = []        # previous sessions, oldest first
        self.paused = False
        self.last_note = "Waiting for Wednesday 14:30."
        self.closed: List[Dict] = []
        self._entered_on: Optional[date] = None
        self._lock = threading.RLock()
        self._load()

    # ------------------------------------------------------------------ persistence
    def _save(self):
        # 1. Primary: Save to MongoDB
        if USE_MONGODB and (STATE_FILE == DEFAULT_STATE_FILE):
            try:
                from database import get_db
                db = get_db()
                if self.position:
                    db.save_active_position("weekly_spread", {
                        "position": self.position,
                        "entered_on": str(self._entered_on or ""),
                    })
                else:
                    db.clear_active_position("weekly_spread")
            except Exception as ex:
                logger.warning(f"Could not save weekly spread to MongoDB: {ex}")

        # 2. Local JSON mirror / offline fallback
        try:
            os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"position": self.position, "entered_on": str(self._entered_on or "")}, f, indent=2)
            os.replace(tmp, STATE_FILE)                       # atomic: never a half-written file
        except Exception as e:
            logger.error(f"Could not save weekly spread state: {e}")

    def _load(self):
        # 1. Primary: Load from MongoDB
        if USE_MONGODB and (STATE_FILE == DEFAULT_STATE_FILE):
            try:
                from database import get_db
                db = get_db()
                if db.is_connected():
                    data = db.load_active_position("weekly_spread")
                    if data:
                        self.position = data.get("position")
                        if data.get("entered_on"):
                            self._entered_on = date.fromisoformat(data["entered_on"])
                        if self.position:
                            self.ledger.register_open("WEEKLY", ENGINE, self.position["stop_inr"] + self.position["est_charges"])
                            logger.info(f"♻️ Restored open weekly spread from MongoDB: {self.position['label']} (mode {self.position['mode']})")
                            return
            except Exception as ex:
                logger.warning(f"Could not load weekly spread from MongoDB: {ex}")

        # 2. Local JSON fallback
        if not os.path.exists(STATE_FILE):
            return
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                data = json.load(f)
            self.position = data.get("position")
            if data.get("entered_on"):
                self._entered_on = date.fromisoformat(data["entered_on"])
            if self.position:
                self.ledger.register_open("WEEKLY", ENGINE, self.position["stop_inr"] + self.position["est_charges"])
                logger.info(f"♻️ Restored open weekly spread: {self.position['label']} (mode {self.position['mode']})")
        except Exception as e:
            logger.error(f"Could not read weekly spread state ({e}) - check data/positions/ manually!")

    # ------------------------------------------------------------------ helpers
    def set_daily_closes(self, closes: List[float]):
        self.daily_closes = list(closes)

    def _live(self) -> bool:
        return self.mode_getter() == "LIVE_TRADING"

    def _quotes(self, legs: List[Dict]) -> Dict[str, float]:
        if not self.conn:
            return {}
        q = self.conn.get_quotes({"NFO": [l["token"] for l in legs]}, mode="LTP")
        return {t: float(v.get("ltp") or 0) for t, v in q.items() if float(v.get("ltp") or 0) > 0}

    def _send(self, leg: Dict, is_buy: bool, qty: int) -> Dict:
        r = self.conn.place_order("NFO", leg["symbol"], leg["token"], qty, is_buy, producttype="CARRYFORWARD")
        if r.get("partial") or r.get("unknown"):
            self.paused = True
            self.ledger.global_halt = True
            logger.critical(f"🚨 {leg['symbol']}: fill partial/unknown — ALL trading HALTED, check the Angel One app!")
        return r

    # ------------------------------------------------------------------ entry
    def _entry_due(self, now: datetime) -> bool:
        start = Config.SELL_WEEKLY_ENTRY_TIME
        end = (datetime.combine(now.date(), start) + timedelta(minutes=30)).time()
        if not (start <= now.time() <= end) or self._entered_on == now.date() or not self.inst:
            return False
        expiry = self.inst.nearest_expiry(now.date() + timedelta(days=1))
        return bool(expiry) and (expiry - now.date()).days == Config.SELL_WEEKLY_ENTRY_DTE

    def try_enter(self, spot: float, vix: Optional[float], now: datetime) -> bool:
        with self._lock:
            if Config.SELL_MODE != "WEEKLY_SPREAD" or self.paused or self.position or not self._entry_due(now):
                return False
            self._entered_on = now.date()                     # one attempt per Wednesday
            if self._live() and not Config.SELL_WEEKLY_ALLOW_LIVE:
                self.last_note = "LIVE weekly selling disabled (SELL_WEEKLY_ALLOW_LIVE=False) - paper only."
                logger.warning(self.last_note)
                return False
            if not self.conn or not self.inst or len(self.daily_closes) < 20 or not vix:
                self.last_note = "Skipped: need broker quotes, 20 daily closes and VIX."
                return False
            expiry = self.inst.nearest_expiry(now.date() + timedelta(days=1))
            if not expiry:
                self.last_note = "Skipped: no listed expiry."
                return False
            t_years = max((datetime.combine(expiry, time(15, 30)) - now).total_seconds() / (365 * 86400), 1 / 365)
            em = spot * vix / 100 * math.sqrt(t_years)
            bull = spot > sum(self.daily_closes[-20:]) / 20
            w = Config.SELL_WEEKLY_WING_PTS
            if bull:
                short_k = int(math.floor((spot - Config.SELL_WEEKLY_EM_MULT * em) / 50) * 50)
                spec = [("hedge", short_k - w, "PE", True), ("short", short_k, "PE", False)]
                structure = "BULL_PUT"
            else:
                short_k = int(math.ceil((spot + Config.SELL_WEEKLY_EM_MULT * em) / 50) * 50)
                spec = [("hedge", short_k + w, "CE", True), ("short", short_k, "CE", False)]
                structure = "BEAR_CALL"
            legs = []
            for name, k, typ, is_buy in spec:
                c = self.inst.get_option(k, typ, expiry)
                if not c or c["expiry"] != expiry.strftime("%d%b%Y").upper():
                    self.last_note = f"Skipped: {k}{typ} for {expiry} not listed."
                    return False
                legs.append({"name": name, "strike": k, "type": typ, "is_buy": is_buy,
                             "symbol": c["symbol"], "token": c["token"]})
            px = self._quotes(legs)
            if len(px) < len(legs):
                self.last_note = "Skipped: missing leg quotes."
                return False
            for l in legs:
                l["entry"] = px[l["token"]]
            credit = sum(-l["entry"] if l["is_buy"] else l["entry"] for l in legs)
            qty = self.inst.nifty_lot_size(Config.LOT_SIZE)
            if credit < Config.SELL_WEEKLY_MIN_CREDIT:
                self.last_note = f"Skipped: credit {credit:.1f} pts < {Config.SELL_WEEKLY_MIN_CREDIT}."
                return False
            stop_inr = min(Config.SELL_WEEKLY_STOP_X_CREDIT * credit * qty, Config.SELL_WEEKLY_MAX_LOSS_INR)
            est_ch = 4 * Config.BROKERAGE_PER_ORDER * 1.18 + 40.0
            if not self.ledger.can_trade(new_risk=stop_inr + est_ch, engine=ENGINE):
                self.last_note = "Skipped: selling risk budget / monthly room exhausted."
                return False
            margin = self._margin(legs, qty)
            if margin > Config.CAPITAL_OPTIONS_SELL:
                self.last_note = f"Skipped: margin ₹{margin:,.0f} > selling bucket ₹{Config.CAPITAL_OPTIONS_SELL:,.0f}."
                return False

            if self._live():                                  # wing FIRST, then the short
                filled = []
                for l in sorted(legs, key=lambda x: not x["is_buy"]):
                    r = self._send(l, l["is_buy"], qty)
                    if not r.get("ok"):
                        for f in sorted(filled, key=lambda x: x["is_buy"]):
                            u = self._send(f, not f["is_buy"], qty)
                            if not u.get("ok"):
                                self.paused = True
                                self.ledger.global_halt = True
                                logger.critical(f"🚨 Weekly spread UNWIND FAILED for {f['symbol']} — close it manually!")
                        self.last_note = f"Entry failed at {l['symbol']} ({r.get('message')}); filled legs unwound."
                        return False
                    l["entry"] = r.get("avg_price") or l["entry"]
                    filled.append(l)
                credit = sum(-l["entry"] if l["is_buy"] else l["entry"] for l in legs)

            label = f"{structure} -{short_k}{legs[0]['type']}/+{legs[0]['strike']}{legs[0]['type']} exp {expiry:%d-%b}"
            self.position = {"label": label, "structure": structure, "legs": legs, "qty": qty, "credit": round(credit, 2),
                             "stop_inr": round(stop_inr, 0), "est_charges": round(est_ch, 0), "expiry": str(expiry),
                             "entry_time": now.strftime("%Y-%m-%d %H:%M"), "spot_entry": spot, "mode": self.mode_getter(),
                             "peak_frac": 0.0, "stop_frac": -stop_inr / (credit * qty), "pnl": 0.0, "stale_quotes": 0,
                             "margin_est": round(margin, 0)}
            self.ledger.register_open("WEEKLY", ENGINE, stop_inr + est_ch)
            self._save()
            self.last_note = f"Entered {label}: credit {credit:.1f} pts (₹{credit * qty:,.0f}), stop ₹{stop_inr:,.0f}."
            logger.info("🛡️ [WEEKLY SPREAD] " + self.last_note)
            return True

    def _margin(self, legs, qty) -> float:
        try:
            res = self.conn.smart_api.getMarginApi({"positions": [
                {"exchange": "NFO", "qty": qty, "price": 0, "productType": "CARRYFORWARD", "token": l["token"],
                 "tradeType": "BUY" if l["is_buy"] else "SELL", "orderType": "MARKET"} for l in legs]})
            m = float(((res or {}).get("data") or {}).get("totalMarginRequired") or 0)
            if m > 0:
                return m
        except Exception as e:
            logger.debug(f"getMarginApi: {e}")
        return Config.SELL_WEEKLY_WING_PTS * qty * 1.5     # conservative fallback

    # ------------------------------------------------------------------ management
    def manage(self, now: datetime) -> Optional[dict]:
        with self._lock:
            pos = self.position
            if not pos or pos.get("exit_failed"):
                return None
            if now.weekday() >= 5 or not (time(9, 15) <= now.time() <= time(15, 30)):
                return None
            px = self._quotes(pos["legs"])
            if len(px) < len(pos["legs"]):
                pos["stale_quotes"] += 1                       # never exit on missing data
                return None
            pos["stale_quotes"] = 0
            for l in pos["legs"]:
                l["ltp"] = px[l["token"]]
            cost = sum(-l["ltp"] if l["is_buy"] else l["ltp"] for l in pos["legs"])
            frac = (pos["credit"] - cost) / pos["credit"]
            pos["pnl"] = round((pos["credit"] - cost) * pos["qty"], 2)
            pos["peak_frac"] = max(pos["peak_frac"], frac)
            for trigger, lock in Config.SELL_WEEKLY_LADDER:
                if pos["peak_frac"] >= trigger:
                    pos["stop_frac"] = max(pos["stop_frac"], lock)
            reason = None
            if now.date() >= date.fromisoformat(pos["expiry"]) and now.time() >= Config.SELL_WEEKLY_EXPIRY_EXIT:
                reason = "EXPIRY_EXIT"
            elif frac >= Config.SELL_WEEKLY_TARGET:
                reason = "TARGET"
            elif frac <= pos["stop_frac"]:
                reason = ("LADDER_LOCK" if pos["stop_frac"] > 0 else "BREAK_EVEN_EXIT" if pos["stop_frac"] == 0
                          else "LADDER_EXIT" if pos["peak_frac"] >= Config.SELL_WEEKLY_LADDER[0][0] else "STOP_LOSS")
            self._save()
            return self._close(reason, now) if reason else None

    def _close(self, reason: str, now: datetime) -> Optional[dict]:
        pos = self.position
        if pos["mode"] == "LIVE_TRADING":
            order = [(l, True) for l in pos["legs"] if not l["is_buy"]] + [(l, False) for l in pos["legs"] if l["is_buy"]]
            for leg, is_buy in order:                          # short bought back FIRST
                r = self._send(leg, is_buy, pos["qty"])
                if not r.get("ok"):
                    r = self._send(leg, is_buy, pos["qty"])
                if not r.get("ok"):
                    pos["exit_failed"] = True
                    self.paused = True
                    self._save()
                    logger.critical(f"🚨 WEEKLY SPREAD EXIT FAILED for {leg['symbol']} — close it manually!")
                    return None
                leg["ltp"] = r.get("avg_price") or leg.get("ltp", leg["entry"])
        cost = sum(-l.get("ltp", l["entry"]) if l["is_buy"] else l.get("ltp", l["entry"]) for l in pos["legs"])
        gross = (pos["credit"] - cost) * pos["qty"]
        ch_legs = [{"buy": l.get("ltp", l["entry"]), "sell": l["entry"]} if not l["is_buy"] else
                   {"buy": l["entry"], "sell": l.get("ltp", l["entry"])} for l in pos["legs"]]
        charges = OrderManager.calculate_charges(ch_legs, pos["qty"])
        net = self.ledger.record(ENGINE, pos["mode"], pos["label"], "WEEKLY_SPREAD", "SELL", pos["qty"],
                                 pos["credit"], cost, gross, charges["total_taxes"], reason,
                                 broker_charges=charges["total_taxes"] - charges["slippage"])
        rec = {"symbol": pos["label"], "type": "WEEKLY_SPREAD", "qty": pos["qty"], "entry_p": pos["credit"],
               "exit_p": round(cost, 2), "net_pnl": net, "net_realized_cash": net, "reason": reason,
               "exit_time": now.strftime("%H:%M:%S"), "entry_time": pos["entry_time"]}
        self.closed.append(rec)
        logger.info(f"📕 [WEEKLY SPREAD] {pos['label']} closed: {reason} | net ₹{net:+,.0f}")
        self.position = None
        self.ledger.release("WEEKLY")
        self._save()
        return rec

    def close_now(self, reason: str = "MANUAL_EMERGENCY_SQUAREOFF") -> Optional[dict]:
        with self._lock:
            if not self.position:
                return None
            px = self._quotes(self.position["legs"])
            for l in self.position["legs"]:
                l["ltp"] = px.get(l["token"], l.get("ltp", l["entry"]))
            return self._close(reason, datetime.now())

    # ------------------------------------------------------------------ reporting
    def expected_broker_positions(self) -> Dict[str, int]:
        pos = self.position
        if not pos or pos["mode"] != "LIVE_TRADING":
            return {}
        return {l["symbol"]: (pos["qty"] if l["is_buy"] else -pos["qty"]) for l in pos["legs"]}

    def state(self) -> dict:
        return {"mode": Config.SELL_MODE, "paused": self.paused, "note": self.last_note,
                "position": self.position, "closed": self.closed[-10:],
                "budget": Config.SELL_WEEKLY_MAX_LOSS_INR}
