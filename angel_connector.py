"""
Angel One SmartAPI Client Connector
Handles automated TOTP session authentication, profile retrieval, and live LTP quotes.
"""
import time
import logging
import threading
from datetime import datetime
from typing import Dict, List
import pyotp
from SmartApi import SmartConnect

# The SmartAPI library logs full request headers (Bearer token + API key) on every error,
# to the console AND to logs/<date>/app.log. Silence it; this module logs its own errors.
try:
    import logzero
    logzero.loglevel(logging.CRITICAL + 1)
except Exception:
    pass

logger = logging.getLogger("AngelConnector")
_RATE_LOCK = threading.Lock()
_LAST_CALL: Dict[str, float] = {}
_SHARED = None


def get_shared_connector():
    """One login per process: every engine (feed, options, stocks) shares this session."""
    global _SHARED
    if _SHARED is None:
        from config import Config
        if not Config.ANGEL_API_KEY or "YOUR_" in Config.ANGEL_API_KEY:
            return None
        c = AngelConnector(Config.ANGEL_API_KEY, Config.ANGEL_CLIENT_CODE,
                           Config.ANGEL_PIN, Config.ANGEL_TOTP_SECRET)
        if c.connect() and c.smart_api is not None:
            _SHARED = c
    return _SHARED

class AngelConnector:
    def __init__(self, api_key: str, client_code: str, pin: str, totp_secret: str):
        self.api_key = api_key
        self.client_code = client_code
        self.pin = pin
        self.totp_secret = totp_secret
        self.smart_api = None
        self.auth_token = None
        self.feed_token = None
        self.is_connected = False

    def connect(self) -> bool:
        if not self.api_key or "YOUR_" in self.api_key:
            print("[AUTH] SmartAPI Credentials not configured. Running in Mock/Simulated Connection Mode.")
            self.is_connected = True
            return True

        try:
            totp = pyotp.TOTP(self.totp_secret).now()
            self.smart_api = SmartConnect(api_key=self.api_key)
            session = self.smart_api.generateSession(self.client_code, self.pin, totp)

            if session and session.get("status"):
                self.auth_token = session["data"]["jwtToken"]
                self.feed_token = self.smart_api.getfeedToken()
                self.is_connected = True
                print(f"[AUTH] ✅ Logged into Angel One successfully as {self.client_code}!")
                return True
            else:
                print(f"[AUTH] ❌ Login Failed: {session.get('message', 'Unknown error')}")
                return False
        except Exception as e:
            print(f"[AUTH] ❌ Exception during Angel One authentication: {e}")
            return False

    def relogin(self) -> bool:
        """Fresh session (Angel JWT expires daily). Called by the pre-market job / feed watchdog."""
        self.is_connected = False
        ok = self.connect()
        logger.info(f"🔐 Angel re-login {'OK' if ok else 'FAILED'}")
        return ok

    def get_ltp(self, exchange: str, tradingsymbol: str, symboltoken: str) -> float:
        """Fetches live Last Traded Price (LTP) from Angel One API."""
        if not self.smart_api or not self.is_connected:
            return 0.0
        try:
            data = self.smart_api.ltpData(exchange, tradingsymbol, symboltoken)
            if data and data.get("status"):
                return float(data["data"]["ltp"])
        except Exception:
            pass
        return 0.0

    # ------------------------------------------------------------------
    # RATE-LIMITED MARKET DATA (shared by every engine)
    # ------------------------------------------------------------------
    def _throttle(self, key: str, min_gap: float):
        with _RATE_LOCK:
            last = _LAST_CALL.get(key, 0.0)
            wait = min_gap - (time.time() - last)
            if wait > 0:
                time.sleep(wait)
            _LAST_CALL[key] = time.time()

    def get_quotes(self, exchange_tokens: Dict[str, List[str]], mode: str = "FULL") -> Dict[str, dict]:
        """
        Batched getMarketData. Returns {token: quote_dict}.
        FULL quote has: ltp, open, high, low, close(prev close), avgPrice (=exchange VWAP),
        tradeVolume, percentChange, netChange, exchFeedTime ...
        """
        out: Dict[str, dict] = {}
        if not self.smart_api or not self.is_connected:
            return out
        for exch, tokens in exchange_tokens.items():
            tokens = [str(t) for t in tokens]
            for i in range(0, len(tokens), 50):          # API max 50 tokens / call
                chunk = tokens[i:i + 50]
                for attempt in range(2):                 # one retry on timeout / glitch
                    self._throttle("quote", 0.12)
                    try:
                        res = self.smart_api.getMarketData(mode=mode, exchangeTokens={exch: chunk})
                        if res and res.get("status") and res.get("data"):
                            for q in res["data"].get("fetched", []) or []:
                                out[str(q.get("symbolToken"))] = q
                        break
                    except Exception as e:
                        logger.warning(f"getMarketData error ({exch}, try {attempt + 1}): {e}")
                        time.sleep(1.0)
        return out

    def get_candles(self, exchange: str, token: str, interval: str,
                    from_dt: datetime, to_dt: datetime) -> List[dict]:
        """Historical candles: interval ONE_MINUTE / FIVE_MINUTE / FIFTEEN_MINUTE / ONE_DAY ..."""
        if not self.smart_api or not self.is_connected:
            return []
        params = {"exchange": exchange, "symboltoken": str(token), "interval": interval,
                  "fromdate": from_dt.strftime("%Y-%m-%d %H:%M"), "todate": to_dt.strftime("%Y-%m-%d %H:%M")}
        res, last_err = None, None
        for attempt in range(5):                          # API limit ~3/sec & ~180/min -> back off
            self._throttle("candle", 0.4)
            try:
                res = self.smart_api.getCandleData(params)
                break
            except Exception as e:
                last_err = e
                if "access rate" not in str(e).lower():
                    break
                time.sleep(2.0 * (attempt + 1))
        if res is None:
            logger.warning(f"getCandleData error {exchange}:{token} {interval}: {last_err}")
            return []
        try:
            rows = (res or {}).get("data") or []
            out = []
            for r in rows:
                ts = datetime.fromisoformat(str(r[0])).replace(tzinfo=None)
                out.append({"timestamp": ts, "open": float(r[1]), "high": float(r[2]),
                            "low": float(r[3]), "close": float(r[4]), "volume": float(r[5])})
            return out
        except Exception as e:
            logger.warning(f"getCandleData error {exchange}:{token} {interval}: {e}")
            return []

    # ------------------------------------------------------------------
    # ORDERS (with fill confirmation)
    # ------------------------------------------------------------------
    def place_order(self, exchange: str, tradingsymbol: str, symboltoken: str, quantity: int,
                    is_buy: bool, producttype: str = "INTRADAY") -> dict:
        """
        Places a MARKET order and waits for the exchange status.
        Returns {"ok": bool, "order_id", "avg_price", "status", "message"}.
        ok=True ONLY when the order is fully 'complete'.
        """
        if not self.smart_api or not self.is_connected:
            return {"ok": False, "message": "API not connected"}
        if not symboltoken or str(symboltoken) == "0":
            return {"ok": False, "message": f"Invalid symbol token for {tradingsymbol}"}
        params = {
            "variety": "NORMAL", "tradingsymbol": tradingsymbol, "symboltoken": str(symboltoken),
            "transactiontype": "BUY" if is_buy else "SELL", "exchange": exchange,
            "ordertype": "MARKET", "producttype": producttype, "duration": "DAY",
            "quantity": str(int(quantity)),
        }
        try:
            self._throttle("order", 0.15)
            res = self.smart_api.placeOrderFullResponse(params)
        except Exception as e:
            # Network error / timeout: the order MAY have reached the exchange. Never assume it didn't.
            logger.critical(f"🚨 Order placement error for {tradingsymbol} ({e}) — state UNKNOWN, check broker!")
            return {"ok": False, "unknown": True, "message": str(e)}
        if not res or not res.get("status") or not res.get("data"):
            return {"ok": False, "message": (res or {}).get("message", "order rejected")}   # clean reject
        order_id = str(res["data"].get("orderid", ""))
        return self.wait_for_fill(order_id)

    def wait_for_fill(self, order_id: str, timeout_s: float = 8.0) -> dict:
        deadline = time.time() + timeout_s
        last = {"ok": False, "order_id": order_id, "status": "unknown", "message": "fill not confirmed"}
        while time.time() < deadline:
            time.sleep(0.6)
            try:
                book = self.smart_api.orderBook()
                for o in (book or {}).get("data") or []:
                    if str(o.get("orderid")) != order_id:
                        continue
                    st = str(o.get("status", "")).lower()
                    last = {"ok": st == "complete", "order_id": order_id, "status": st,
                            "avg_price": float(o.get("averageprice") or 0.0),
                            "filled_qty": int(float(o.get("filledshares") or 0)),
                            "message": o.get("text", "")}
                    if st in ("complete", "rejected", "cancelled"):
                        return last
            except Exception as e:
                last["message"] = str(e)
        # Timed out while still open: cancel the remainder, then read the FINAL state, so a late
        # fill can never leave a position the bot does not know about.
        try:
            self.smart_api.cancelOrder(order_id, "NORMAL")
        except Exception:
            pass
        time.sleep(1.0)
        try:
            found = False
            for o in (self.smart_api.orderBook() or {}).get("data") or []:
                if str(o.get("orderid")) == order_id:
                    found = True
                    filled = int(float(o.get("filledshares") or 0))
                    last.update({"status": str(o.get("status", "")).lower(), "filled_qty": filled,
                                 "avg_price": float(o.get("averageprice") or 0.0)})
                    last["ok"] = last["status"] == "complete"
                    if filled and not last["ok"]:
                        last["partial"] = True
                        logger.critical(f"🚨 Order {order_id} PARTIALLY filled ({filled}) after timeout — check broker!")
            if not found:
                last["unknown"] = True
                logger.critical(f"🚨 Order {order_id} not in the order book after timeout — state UNKNOWN")
        except Exception as e:
            last["message"] = f"final status unknown: {e}"
            last["unknown"] = True
        return last

    def get_rms_funds(self) -> dict:
        """Fetches real account funds and margin limits from Angel One."""
        if not self.smart_api or not self.is_connected:
            return {"available_cash": 0.0, "net": 0.0, "collateral": 0.0}
        try:
            res = self.smart_api.rmsLimit()
            if res and res.get("status") and res.get("data"):
                d = res["data"]
                return {
                    "available_cash": float(d.get("availablecash", 0.0) or 0.0),
                    "net": float(d.get("net", 0.0) or 0.0),
                    "collateral": float(d.get("collateral", 0.0) or 0.0),
                    "m2m_unrealized": float(d.get("m2munrealized", 0.0) or 0.0),
                    "m2m_realized": float(d.get("m2mrealized", 0.0) or 0.0)
                }
        except Exception as e:
            print(f"[ANGEL RMS] Error: {e}")
        return {"available_cash": 0.0, "net": 0.0, "collateral": 0.0}

    def get_all_holdings(self) -> dict:
        """Fetches real user delivery equity share holdings."""
        if not self.smart_api or not self.is_connected:
            return {"holdings": [], "total_holding_value": 0.0, "total_inv_value": 0.0, "total_pnl": 0.0}
        try:
            res = self.smart_api.allholding()
            if res and res.get("status") and res.get("data"):
                d = res["data"]
                raw_h = d.get("holdings", [])
                tot = d.get("totalholding", {})
                clean_holdings = []
                for it in raw_h:
                    q = int(it.get("quantity", 0) or 0) + int(it.get("t1quantity", 0) or 0)
                    avg_p = float(it.get("averageprice", 0.0) or 0.0)
                    ltp = float(it.get("ltp", 0.0) or 0.0)
                    cur_v = round(q * ltp, 2)
                    inv_v = round(q * avg_p, 2)
                    pnl = float(it.get("profitandloss", 0.0) or 0.0)
                    pnl_pct = float(it.get("pnlpercentage", 0.0) or 0.0)
                    clean_holdings.append({
                        "symbol": it.get("tradingsymbol", ""),
                        "exchange": it.get("exchange", "NSE"),
                        "quantity": q,
                        "avg_price": avg_p,
                        "ltp": ltp,
                        "invested": inv_v,
                        "current_value": cur_v,
                        "pnl": pnl,
                        "pnl_pct": pnl_pct
                    })
                return {
                    "holdings": clean_holdings,
                    "total_holding_value": float(tot.get("totalholdingvalue", 0.0) or 0.0),
                    "total_inv_value": float(tot.get("totalinvvalue", 0.0) or 0.0),
                    "total_pnl": float(tot.get("totalprofitandloss", 0.0) or 0.0),
                    "total_pnl_pct": float(tot.get("totalpnlpercentage", 0.0) or 0.0)
                }
        except Exception as e:
            print(f"[ANGEL HOLDINGS] Error: {e}")
        return {"holdings": [], "total_holding_value": 0.0, "total_inv_value": 0.0, "total_pnl": 0.0}

    def get_real_positions(self) -> list:
        """Fetches active real F&O and intraday positions from Angel One."""
        if not self.smart_api or not self.is_connected:
            return []
        try:
            res = self.smart_api.position()
            if res and res.get("status") and res.get("data"):
                return res["data"] or []
        except Exception as e:
            print(f"[ANGEL POSITIONS] Error: {e}")
        return []

    def get_real_trades(self) -> list:
        """Fetches executed real trades today from Angel One."""
        if not self.smart_api or not self.is_connected:
            return []
        try:
            res = self.smart_api.tradeBook()
            if res and res.get("status") and res.get("data"):
                return res["data"] or []
        except Exception as e:
            print(f"[ANGEL TRADEBOOK] Error: {e}")
        return []

