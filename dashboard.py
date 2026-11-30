"""
===============================================================================
SD_ALGO_2 - DASHBOARD SERVER  (UI lives in ui/index.html)
===============================================================================
GET  /                -> ui/index.html
GET  /api/status      -> live state of all 3 engines + risk + chart candles
GET  /api/forecast    -> today's pre-market plan (strategy/forecast.py)
POST /api/action      -> {"action": ...}
        toggle_pause | emergency_square_off | reset_kill_switch | set_mode {mode}
        toggle_environment {mode, confirm:"LIVE"} | regenerate_forecast
Binds to 127.0.0.1 only.
===============================================================================
"""
import os
import json
import socket
import logging
import threading
from datetime import datetime, date
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse
from config import Config

logger = logging.getLogger("WebDashboard")
UI_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui", "index.html")
_BOT = None


def _json_default(o):
    if isinstance(o, (datetime, date)):
        return o.isoformat()
    if isinstance(o, set):
        return sorted(o)
    return str(o)


def _epoch(ts) -> int:
    """Chart time: IST wall-clock as if UTC, so the chart axis shows Indian market time."""
    if not hasattr(ts, "timestamp"):
        return 0
    ts = ts.replace(tzinfo=None)
    return int((ts - datetime(1970, 1, 1)).total_seconds())


def build_status() -> dict:
    bot = _BOT
    if bot is None or not hasattr(bot, "order_manager"):
        return {"status": "INITIALIZING", "trading_mode": Config.ENVIRONMENT,
                "server_time": datetime.now().strftime("%H:%M:%S")}
    om, eng, agg = bot.order_manager, bot.index_engine, bot.aggregator
    st = om.get_dashboard_state()
    stream = getattr(bot, "stream", None)
    st["market_status"] = getattr(stream, "market_status", "UNKNOWN")
    st["market_status_desc"] = getattr(stream, "market_status_desc", "")
    st["feed_simulated"] = bool(getattr(stream, "is_simulated", False))

    bars = list(eng.candles_1m[-380:])
    cur = agg.cur_1m
    if cur and (not bars or cur["timestamp"].replace(tzinfo=None) > bars[-1]["timestamp"]):
        t = cur["timestamp"].replace(tzinfo=None).time()
        if t.hour * 60 + t.minute >= 555 and t.hour * 60 + t.minute < 930:     # 09:15-15:30 only
            bars.append(cur)
    st["candles"] = [{"time": _epoch(b["timestamp"]), "open": b["open"], "high": b["high"],
                      "low": b["low"], "close": b["close"]} for b in bars]
    spot = float(cur["close"]) if cur else (eng.candles_1m[-1]["close"] if eng.candles_1m else
                                            (float(agg.history_1m[-1]["close"]) if agg.history_1m else None))
    st["spot"] = spot
    fc = getattr(bot, "forecast", None)
    pdc = (fc.latest.get("levels") or {}).get("pdc") if fc else None
    st["pdc"] = pdc
    st["change"] = round(spot - pdc, 2) if (spot and pdc) else None
    st["change_pct"] = round((spot - pdc) / pdc * 100, 2) if (spot and pdc) else None

    st["engine"] = {
        "regime": eng.current_regime, "decision": eng.last_decision,
        "orb_high": eng.orb_high, "orb_low": eng.orb_low, "orb_locked": eng.orb_established,
        "orb_span": round(eng.orb_high - eng.orb_low, 1) if (eng.orb_high and eng.orb_low) else None,
        "pdh": eng.pdh, "pdl": eng.pdl, "vwap": round(eng.vwap, 1) if eng.vwap else None,
        "vix": eng.india_vix, "is_expiry_day": eng.is_expiry_day,
        "day_high": eng.day_high, "day_low": eng.day_low, "day_open": eng.day_open,
        "trend_share_up": round(eng.vwap_trend_share(True), 3) if eng.vw_total else None,
        "trend_needed": Config.BUY_VWAP_TREND_MIN,
        "buy_span_limit": round(eng.buy_span_limit(spot), 0) if spot else None,
        "dirs_traded": sorted(eng.dirs_traded),
        "sell_mode": Config.SELL_MODE,
        "entry_window": f"{Config.BUY_ENTRY_START:%H:%M}-{Config.BUY_ENTRY_END:%H:%M}",
    }
    oif = getattr(bot, "oi_flow", None)
    st["oi_flow"] = oif.state if oif else {}
    st["fii"] = oif.fii if oif else {}
    se = getattr(bot, "stock_engine", None)
    st["stocks"] = se.get_state() if se else {}
    led = om.ledger
    st["risk"] = {
        "options_net": round(led.daily_net.get("OPTIONS", 0.0), 2),
        "stocks_net": round(led.daily_net.get("STOCKS", 0.0), 2),
        "bot_net": round(led.daily_total, 2), "month_net": round(led.monthly_net, 2),
        "charges_today": round(led.daily_charges, 2),
        "options_cap": Config.MAX_DAILY_LOSS_INR, "stocks_cap": Config.STOCK_MAX_DAILY_LOSS_INR,
        "bot_cap": Config.MAX_DAILY_LOSS_TOTAL_INR, "month_cap": Config.MAX_MONTHLY_LOSS_INR,
        "charge_budget": Config.DAILY_CHARGE_BUDGET_INR, "global_halt": led.global_halt,
        "selling_net": round(led.daily_net.get("SELLING", 0.0), 2), "selling_budget": Config.SELL_WEEKLY_MAX_LOSS_INR,
    }
    wk = getattr(bot, "weekly", None)
    st["weekly"] = wk.state() if wk else {}
    trades = [dict(t, engine="OPTIONS") for t in om.trades_history] + \
             [dict(t, engine="STOCKS") for t in (st["stocks"].get("closed_trades") or [])] + \
             [dict(t, engine="WEEKLY") for t in (st["weekly"].get("closed") or [])]
    st["trades_today"] = sorted(trades, key=lambda t: str(t.get("exit_time", "")))
    st["readiness"] = (fc.latest.get("readiness") or {}).get("label") if fc else None
    st["alerts"] = list(getattr(bot, "alerts", []))
    cap = getattr(bot, "capital", None)
    st["capital"] = cap.snapshot if cap else {}
    if getattr(Config, "USE_MONGODB", True):
        try:
            from database import get_db
            st["mongodb"] = {"enabled": True, "connected": get_db().is_connected(), "database": Config.MONGODB_DB_NAME}
        except Exception:
            st["mongodb"] = {"enabled": True, "connected": False, "database": Config.MONGODB_DB_NAME}
    else:
        st["mongodb"] = {"enabled": False, "connected": False}
    return st


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, default=_json_default).encode("utf-8"), "application/json")

    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                with open(UI_FILE, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            elif path == "/api/status":
                self._json(build_status())
            elif path == "/api/forecast":
                fc = getattr(_BOT, "forecast", None)
                self._json(fc.latest if fc else {"status": "NOT_READY"})
            elif path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
            else:
                self._send(404, b"not found", "text/plain")
        except Exception as e:
            logger.error(f"GET {path}: {e}", exc_info=True)
            self._json({"error": str(e)}, 500)

    def do_POST(self):
        if urlparse(self.path).path != "/api/action":
            return self._send(404, b"not found", "text/plain")
        try:
            n = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception:
            return self._json({"status": "ERROR", "message": "bad json"}, 400)
        action = data.get("action")
        bot = _BOT
        if bot is None:
            return self._json({"status": "ERROR", "message": "bot not ready"}, 503)
        om, se = bot.order_manager, getattr(bot, "stock_engine", None)
        res = {"status": "SUCCESS", "action": action}
        if action == "emergency_square_off":
            res = dict(om.emergency_square_off_all())
            if se:
                se.square_off_all("MANUAL_EMERGENCY_SQUAREOFF")
                se.is_paused = True
            wk = getattr(bot, "weekly", None)
            if wk:
                wk.close_now()
                wk.paused = True
            om.is_paused = True
            res["message"] = "All positions closed (incl. weekly spread), bot paused."
        elif action == "toggle_pause":
            p = om.toggle_pause()
            if se:
                se.is_paused = p
            res["is_paused"] = p
        elif action == "reset_kill_switch":
            om.reset_kill_switch()
        elif action == "set_mode":
            om.set_strategy_mode(data.get("mode", "HYBRID"))
            res["mode"] = om.current_strategy_mode
        elif action == "toggle_environment":
            target = data.get("mode")
            if target == "LIVE_TRADING" and data.get("confirm") != "LIVE":
                return self._json({"status": "ERROR", "message": "Type LIVE to confirm real-money trading."}, 400)
            res["mode"] = om.toggle_trading_mode(target)
            if target == "LIVE_TRADING" and res["mode"] != "LIVE_TRADING":
                return self._json({"status": "ERROR", "message": "LIVE is locked: set LIVE_TRADING_ENABLED = True in "
                                   "config.py only after a profitable paper record."}, 400)
        elif action == "regenerate_forecast":
            fc = getattr(bot, "forecast", None)
            if fc:
                threading.Thread(target=fc.generate, daemon=True).start()
            res["message"] = "Forecast refresh started."
        else:
            return self._json({"status": "ERROR", "message": f"unknown action {action}"}, 400)
        self._json(res)


class _ExclusiveServer(ThreadingHTTPServer):
    """No port sharing: on Windows SO_REUSEADDR lets a 2nd bot bind the same port silently,
    which would mean two bots trading at once. Exclusive bind = single-instance lock."""
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def start_dashboard_server(bot_instance, host: str = Config.DASHBOARD_HOST, port: int = Config.DASHBOARD_PORT):
    global _BOT
    _BOT = bot_instance
    try:
        server = _ExclusiveServer((host, port), Handler)
    except OSError as e:
        raise SystemExit(f"\n❌ Port {port} pehle se use mein hai — shayad bot ka ek aur instance chal raha hai. "
                         f"Do bot ek saath nahi chalne chahiye (LIVE mein orders double ho jayenge). "
                         f"Purana bot band karke dobara chalayein. ({e})")
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    logger.info(f"🌐 Dashboard online: http://{host}:{port}/")
    return server
