"""
===============================================================================
RISK LEDGER - the single source of truth for "how much can we still lose today?"
===============================================================================
Shared by the options engine and the stock engine:
  * realized P&L today / this month (per engine), broker charges used today
  * OPEN RISK: every open position registers its worst-case loss (SL distance x qty
    + charges). A new trade is allowed only if
        open risk + new risk  <=  remaining loss room (day cap minus today's losses)
    for BOTH the engine cap and the whole-bot cap. Profits never enlarge the room.
  * restart-safe: today's trades, loss streaks and P&L are rebuilt from the journal,
    so "first options loss = done for the day" survives a restart
  * PAPER and LIVE are tallied separately (paper losses never eat the live limits)
  * trade_journal.csv: one row per exit (partial exits included)
===============================================================================
"""
import os
import csv
import logging
import threading
from datetime import datetime, date
from typing import Dict, List, Optional
from config import Config

logger = logging.getLogger("RiskLedger")
DEFAULT_JOURNAL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "trade_journal.csv")
JOURNAL = DEFAULT_JOURNAL
USE_MONGODB = getattr(Config, "USE_MONGODB", True)
FIELDS = ["date", "time", "mode", "engine", "symbol", "type", "side", "qty", "entry", "exit",
          "gross_pnl", "charges", "net_pnl", "reason"]
ENGINE_CAPS = {"OPTIONS": lambda: Config.MAX_DAILY_LOSS_INR, "STOCKS": lambda: Config.STOCK_MAX_DAILY_LOSS_INR,
               "SELLING": lambda: Config.SELL_WEEKLY_MAX_LOSS_INR}
POSITIONAL = ("SELLING",)      # multi-day engine: own budget, outside the intraday day-cap room
PARTIAL_REASONS = ("PARTIAL",)


class RiskLedger:
    def __init__(self, mode: Optional[str] = None):
        self._lock = threading.RLock()
        self.mode = mode or Config.ENVIRONMENT
        self.day = date.today()
        self.daily_net: Dict[str, float] = {"OPTIONS": 0.0, "STOCKS": 0.0, "SELLING": 0.0}
        self.daily_charges = 0.0
        self.monthly_net = 0.0
        self.global_halt = False
        self.today_rows: List[dict] = []          # this mode, today
        self.open_risk: Dict[str, tuple] = {}     # key -> (engine, worst-case ₹ loss)
        self._load_from_journal()

    # ------------------------------------------------------------------
    def _load_from_journal(self):
        # 1. First, attempt to restore from MongoDB if enabled
        if USE_MONGODB and (JOURNAL == DEFAULT_JOURNAL):
            try:
                from database import get_db
                db = get_db()
                if db.is_connected():
                    rows = db.get_journal_trades(mode=self.mode)
                    if rows:
                        today = date.today()
                        for r in rows:
                            d = datetime.strptime(str(r["date"]), "%Y-%m-%d").date()
                            if (d.year, d.month) != (today.year, today.month):
                                continue
                            net = float(r.get("net_pnl") or 0)
                            self.monthly_net += net
                            if d == today and r.get("engine") in self.daily_net:
                                self.daily_net[r["engine"]] += net
                                self.daily_charges += float(r.get("charges") or 0)
                                self.today_rows.append({"engine": r["engine"], "net": net, "reason": r.get("reason")})
                        logger.info(f"Ledger restored from MongoDB ({self.mode}): month ₹{self.monthly_net:+.0f}, "
                                    f"today {self.daily_net}, {len(self.today_rows)} exits today")
                        return
            except Exception as ex:
                logger.warning(f"Could not load ledger from MongoDB: {ex}")

        # 2. Local CSV fallback / test file loading
        if not os.path.exists(JOURNAL):
            return
        try:
            today = date.today()
            with open(JOURNAL, newline="", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    if r.get("mode") != self.mode:
                        continue
                    d = datetime.strptime(r["date"], "%Y-%m-%d").date()
                    if (d.year, d.month) != (today.year, today.month):
                        continue
                    net = float(r["net_pnl"] or 0)
                    self.monthly_net += net
                    if d == today and r["engine"] in self.daily_net:
                        self.daily_net[r["engine"]] += net
                        self.daily_charges += float(r["charges"] or 0)
                        self.today_rows.append({"engine": r["engine"], "net": net, "reason": r["reason"]})
            logger.info(f"Ledger restored from CSV ({self.mode}): month ₹{self.monthly_net:+.0f}, today {self.daily_net}, "
                        f"{len(self.today_rows)} exits today")
        except Exception as e:
            logger.warning(f"Could not read journal: {e}")

    def roll_day(self):
        if date.today() != self.day:
            with self._lock:
                if date.today().month != self.day.month:
                    self.monthly_net = 0.0
                self.day = date.today()
                self.daily_net = {"OPTIONS": 0.0, "STOCKS": 0.0, "SELLING": 0.0}
                self.daily_charges = 0.0
                self.today_rows = []
                self.global_halt = False

    def set_mode(self, mode: str):
        """PAPER <-> LIVE: re-base all tallies on the journal rows of the new mode."""
        with self._lock:
            if mode == self.mode:
                return
            self.mode = mode
            self.daily_net = {"OPTIONS": 0.0, "STOCKS": 0.0, "SELLING": 0.0}
            self.daily_charges = self.monthly_net = 0.0
            self.today_rows = []
            self.global_halt = False
            self._load_from_journal()

    # ------------------------------------------------------------------ restart-safe counters
    def entries_today(self, engine: str) -> int:
        """Completed trades today (partial exits are not separate trades)."""
        return sum(1 for r in self.today_rows if r["engine"] == engine
                   and not str(r["reason"]).startswith(PARTIAL_REASONS))

    def loss_streak(self, engine: str) -> int:
        n = 0
        for r in reversed([r for r in self.today_rows if r["engine"] == engine
                           and not str(r["reason"]).startswith(PARTIAL_REASONS)]):
            if r["net"] < 0:
                n += 1
            else:
                break
        return n

    # ------------------------------------------------------------------ open-risk accounting
    @property
    def daily_total(self) -> float:
        return sum(self.daily_net.values())

    def register_open(self, key: str, engine: str, worst_loss: float):
        with self._lock:
            self.open_risk[key] = (engine, max(float(worst_loss), 0.0))

    def release(self, key: str):
        with self._lock:
            self.open_risk.pop(key, None)

    def open_risk_total(self, engine: Optional[str] = None) -> float:
        return sum(v for e, v in self.open_risk.values() if engine is None or e == engine)

    def room(self, engine: str) -> float:
        """
        ₹ that may still be put at risk right now.
        Intraday engines: min(engine room, bot day room); the weekly spread's open risk is NOT
        part of the intraday day room (it has its own budget), but its realized loss is.
        Positional engine: its own budget, never more than what is left of the monthly cap.
        """
        cap = ENGINE_CAPS.get(engine, lambda: Config.MAX_DAILY_LOSS_TOTAL_INR)()
        eng_room = cap + min(self.daily_net.get(engine, 0.0), 0.0) - self.open_risk_total(engine)
        if engine in POSITIONAL:
            month_room = Config.MAX_MONTHLY_LOSS_INR + min(self.monthly_net, 0.0) - self.open_risk_total()
            return min(eng_room, month_room)
        intraday_open = sum(v for e, v in self.open_risk.values() if e not in POSITIONAL)
        bot_room = Config.MAX_DAILY_LOSS_TOTAL_INR + min(self.daily_total, 0.0) - intraday_open
        return min(bot_room, eng_room)

    # ------------------------------------------------------------------ the gate
    def can_trade(self, est_charges: float = 0.0, new_risk: float = 0.0, engine: Optional[str] = None) -> bool:
        self.roll_day()
        if self.global_halt:
            return False
        if self.daily_total <= -Config.MAX_DAILY_LOSS_TOTAL_INR:
            logger.warning(f"🚨 [GLOBAL KILL SWITCH] Bot daily loss ₹{self.daily_total:.0f} hit cap")
            self.global_halt = True
            return False
        if self.monthly_net <= -Config.MAX_MONTHLY_LOSS_INR:
            logger.warning(f"🚨 [MONTHLY KILL SWITCH] Month loss ₹{self.monthly_net:.0f}")
            self.global_halt = True
            return False
        if est_charges and self.daily_charges + est_charges > Config.DAILY_CHARGE_BUDGET_INR:
            logger.info(f"Charge budget: ₹{self.daily_charges:.0f} used + ₹{est_charges:.0f} > "
                        f"₹{Config.DAILY_CHARGE_BUDGET_INR:.0f}/day -> no new trade")
            return False
        if new_risk and engine and new_risk > self.room(engine) + 1e-6:
            logger.info(f"Risk room: new trade risks ₹{new_risk:.0f} but only ₹{self.room(engine):.0f} left "
                        f"(open risk ₹{self.open_risk_total():.0f}) -> no new trade")
            return False
        return True

    # ------------------------------------------------------------------
    def record(self, engine: str, mode: str, symbol: str, typ: str, side: str, qty: int,
               entry: float, exit_: float, gross: float, charges: float, reason: str,
               broker_charges: float = None):
        net = round(gross - charges, 2)
        with self._lock:
            if mode == self.mode:
                self.daily_charges += charges if broker_charges is None else broker_charges
                self.daily_net[engine] = self.daily_net.get(engine, 0.0) + net
                self.monthly_net += net
                self.today_rows.append({"engine": engine, "net": net, "reason": reason})

            now = datetime.now()
            # 1. MongoDB record (primary)
            if USE_MONGODB and (JOURNAL == DEFAULT_JOURNAL):
                try:
                    from database import get_db
                    db = get_db()
                    db.record_trade({
                        "date": now.strftime("%Y-%m-%d"),
                        "time": now.strftime("%H:%M:%S"),
                        "mode": mode,
                        "engine": engine,
                        "symbol": symbol,
                        "type": typ,
                        "side": side,
                        "qty": qty,
                        "entry": round(entry, 2),
                        "exit": round(exit_, 2),
                        "gross_pnl": round(gross, 2),
                        "charges": round(charges, 2),
                        "net_pnl": net,
                        "reason": reason,
                    })
                except Exception as ex:
                    logger.warning(f"MongoDB record failed: {ex}")

            # 2. Local CSV mirror / audit file
            try:
                exists = os.path.exists(JOURNAL)
                with open(JOURNAL, "a", newline="", encoding="utf-8") as f:
                    w = csv.DictWriter(f, fieldnames=FIELDS)
                    if not exists:
                        w.writeheader()
                    w.writerow({"date": now.strftime("%Y-%m-%d"), "time": now.strftime("%H:%M:%S"),
                                "mode": mode, "engine": engine, "symbol": symbol, "type": typ, "side": side,
                                "qty": qty, "entry": round(entry, 2), "exit": round(exit_, 2),
                                "gross_pnl": round(gross, 2), "charges": round(charges, 2),
                                "net_pnl": net, "reason": reason})
            except Exception as e:
                logger.warning(f"Journal write failed: {e}")
        return net


_LEDGER = None


def get_ledger() -> RiskLedger:
    global _LEDGER
    if _LEDGER is None:
        _LEDGER = RiskLedger()
    return _LEDGER
