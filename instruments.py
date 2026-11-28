"""
===============================================================================
INSTRUMENT MASTER - Angel One Scrip Master resolver (single source of truth)
===============================================================================
- Daily-refreshed OpenAPIScripMaster.json cache
- NIFTY option contract lookup (strike / CE-PE / nearest real expiry from master,
  so weekly-expiry weekday changes by NSE never break the bot)
- NIFTY near-month future (used for index VWAP because the index has no volume)
- NSE cash equity tokens + F&O stock universe (liquid stocks for intraday)
===============================================================================
"""
import os
import json
import logging
import urllib.request
from datetime import datetime, date
from typing import Optional, Dict, List

logger = logging.getLogger("InstrumentMaster")

SCRIP_MASTER_URL = "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json"
CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scrip_master_cache.json")

NIFTY_INDEX_TOKEN = "99926000"
INDIA_VIX_TOKEN = "99926017"
NIFTY_STRIKE_STEP = 50


def _parse_expiry(s: str) -> Optional[date]:
    try:
        return datetime.strptime(s, "%d%b%Y").date()
    except Exception:
        return None


class InstrumentMaster:
    def __init__(self, auto_load: bool = True):
        self.instruments: List[Dict] = []
        self._nifty_opts: Dict[tuple, List[Dict]] = {}   # (strike, "CE") -> contracts
        self._nifty_futs: List[Dict] = []
        self._equity_by_symbol: Dict[str, Dict] = {}
        self._fno_stock_names: set = set()
        if auto_load:
            self.load()

    # ------------------------------------------------------------------
    def load(self, force_refresh: bool = False):
        fresh = (os.path.exists(CACHE_FILE) and
                 datetime.fromtimestamp(os.path.getmtime(CACHE_FILE)).date() == date.today())
        if force_refresh or not fresh:
            try:
                logger.info("Downloading fresh Angel One scrip master...")
                req = urllib.request.Request(SCRIP_MASTER_URL, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=60) as resp:
                    raw = resp.read().decode("utf-8")
                with open(CACHE_FILE, "w", encoding="utf-8") as f:
                    f.write(raw)
            except Exception as e:
                logger.warning(f"Scrip master download failed ({e}); using cached copy if present.")
        if os.path.exists(CACHE_FILE):
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                self.instruments = json.load(f)
        self._index()
        logger.info(f"Instrument master ready: {len(self.instruments)} instruments, "
                    f"{len(self._fno_stock_names)} F&O stocks.")

    def load_from_list(self, items: List[Dict]):
        """Used by tests to inject a tiny synthetic master."""
        self.instruments = items
        self._index()

    def _index(self):
        self._nifty_opts.clear()
        self._nifty_futs = []
        self._equity_by_symbol.clear()
        self._fno_stock_names = set()
        for it in self.instruments:
            seg = it.get("exch_seg")
            itype = it.get("instrumenttype")
            name = it.get("name")
            if seg == "NFO" and name == "NIFTY" and itype == "OPTIDX":
                try:
                    strike = int(round(float(it.get("strike", 0)) / 100.0))
                except Exception:
                    continue
                key = (strike, it.get("symbol", "")[-2:])
                self._nifty_opts.setdefault(key, []).append(it)
            elif seg == "NFO" and name == "NIFTY" and itype == "FUTIDX":
                self._nifty_futs.append(it)
            elif seg == "NFO" and itype == "FUTSTK":
                self._fno_stock_names.add(name)
            elif seg == "NSE" and it.get("symbol", "").endswith("-EQ"):
                self._equity_by_symbol[it["symbol"]] = it

    # ------------------------------------------------------------------
    # NIFTY OPTIONS
    # ------------------------------------------------------------------
    def nearest_expiry(self, on_or_after: Optional[date] = None) -> Optional[date]:
        today = on_or_after or date.today()
        exps = set()
        for contracts in self._nifty_opts.values():
            for c in contracts:
                d = _parse_expiry(c.get("expiry", ""))
                if d and d >= today:
                    exps.add(d)
        return min(exps) if exps else None

    def is_expiry_day(self, d: Optional[date] = None) -> bool:
        d = d or date.today()
        return self.nearest_expiry(d) == d

    def get_option(self, strike: int, opt_type: str, expiry: Optional[date] = None) -> Optional[Dict]:
        """Returns {'symbol','token','strike','type','expiry','lot_size'} or None."""
        opt_type = opt_type.upper()
        contracts = self._nifty_opts.get((int(strike), opt_type), [])
        target = expiry or self.nearest_expiry()
        best = None
        for c in contracts:
            d = _parse_expiry(c.get("expiry", ""))
            if d is None or d < date.today():
                continue
            if target and d == target:
                best = c
                break
            if best is None or d < _parse_expiry(best["expiry"]):
                best = c
        if not best:
            return None
        return {
            "symbol": best["symbol"],
            "token": str(best["token"]),
            "strike": int(strike),
            "type": opt_type,
            "expiry": best["expiry"],
            "lot_size": int(best.get("lotsize", 65)),
            "exchange": "NFO",
        }

    def nifty_future(self) -> Optional[Dict]:
        today = date.today()
        live = [(d, f) for f in self._nifty_futs if (d := _parse_expiry(f.get("expiry", ""))) and d >= today]
        if not live:
            return None
        live.sort(key=lambda x: x[0])
        f = live[0][1]
        return {"symbol": f["symbol"], "token": str(f["token"]), "exchange": "NFO",
                "lot_size": int(f.get("lotsize", 65)), "expiry": f["expiry"]}

    def nifty_lot_size(self, default: int = 65) -> int:
        fut = self.nifty_future()
        return fut["lot_size"] if fut else default

    # ------------------------------------------------------------------
    # EQUITIES
    # ------------------------------------------------------------------
    def equity(self, name: str) -> Optional[Dict]:
        it = self._equity_by_symbol.get(f"{name}-EQ")
        if not it:
            return None
        return {"symbol": it["symbol"], "name": name, "token": str(it["token"]), "exchange": "NSE",
                "tick_size": float(it.get("tick_size", 5)) / 100.0 or 0.05}

    def fno_stock_universe(self) -> List[Dict]:
        """Liquid universe = every stock that has NSE F&O contracts (~200 names)."""
        out = []
        for name in sorted(self._fno_stock_names):
            eq = self.equity(name)
            if eq:
                out.append(eq)
        return out
