"""
===============================================================================
SD_ALGO_2 - MASTER ORCHESTRATOR  (3 engines, one Angel One session)
===============================================================================
1. NIFTY OPTION BUYING   - VWAP trend-day ORB breakout, trailing exits (10:00-13:30)
2. NIFTY HEDGED SELLING  - OFF by default (SELL_MODE); expiry-day spread research mode
   (1 and 2 share one slot: only one NIFTY options position at a time)
3. STOCK INTRADAY (MIS)  - top gainers/losers + VWAP / PDH-PDL / 15m ORB (entries till 11:00)
4. DAILY JOBS            - 08:50 re-login + refresh + forecast, 09:10 forecast update, 09:20 holiday check
Dashboard: http://127.0.0.1:5000/   |   Square-off 14:45 IST
===============================================================================
"""
# .\run_option_bot.bat
import asyncio
import logging
import threading
from datetime import datetime, timedelta, time as dtime
from config import Config
from angel_connector import get_shared_connector
from instruments import InstrumentMaster, NIFTY_INDEX_TOKEN, INDIA_VIX_TOKEN
from data_stream import CandleAggregator, MarketDataStream
from strategy.index_engine import IndexEngine
from execution.order_manager import OrderManager
from execution.stock_engine import StockIntradayEngine
from strategy.oi_flow import OIFlow
from strategy.forecast import PremarketForecast
from execution.risk_ledger import get_ledger
from execution.capital import CapitalManager
from execution.weekly_spread import WeeklySpreadEngine
from dashboard import start_dashboard_server

logger = logging.getLogger("MasterBot")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")


class MasterAlgoBot:
    def __init__(self):
        # single-instance lock FIRST (before login / any trading): exits if another bot is running
        self.dashboard_server = start_dashboard_server(self, host=Config.DASHBOARD_HOST, port=Config.DASHBOARD_PORT)
        self.connector = get_shared_connector() if Config.BROKER == "ANGEL_ONE" else None
        if self.connector is None:
            logger.warning("⚠️ No Angel One session: options use SIMULATED pricing, stock scanner disabled.")

        if Config.USE_MONGODB:
            try:
                from database import get_db
                db = get_db()
                if db.is_connected():
                    logger.info(f"🍃 MongoDB Atlas connected (DB: {Config.MONGODB_DB_NAME})")
                else:
                    logger.warning("⚠️ MongoDB Atlas connection check failed, running with local CSV fallback.")
            except Exception as e:
                logger.warning(f"MongoDB init notice: {e}")

        self.instruments = InstrumentMaster()

        self.index_engine = IndexEngine()
        self.order_manager = OrderManager(broker=Config.BROKER, mode=Config.ENVIRONMENT,
                                          connector=self.connector, instruments=self.instruments)
        self.stock_engine = StockIntradayEngine(self.connector, self.instruments,
                                                mode_getter=lambda: self.order_manager.mode,
                                                risk_reserve=lambda: self.order_manager.risk_reserve_for_stocks())
        self.weekly = WeeklySpreadEngine(self.connector, self.instruments, get_ledger(),
                                         mode_getter=lambda: self.order_manager.mode)
        self.aggregator = CandleAggregator(on_1m_candle_closed=self.on_1m_candle)
        self.stream = MarketDataStream(aggregator=self.aggregator, broker=Config.BROKER)
        self.order_manager.stream_ref = self.stream
        self.nifty_fut = self.instruments.nifty_future()
        self.oi_flow = OIFlow(self.connector, self.instruments)
        try:
            self.oi_flow.load_fii()
        except Exception as e:
            logger.warning(f"FII participant data: {e}")
        self._ctx_lock = threading.Lock()
        self.forecast = PremarketForecast(self.connector, self.instruments, self.oi_flow, get_ledger())
        self._prep_done = self._refresh_done = self._status_checked = None
        self.alerts: list = []                 # shown as a red banner on the dashboard
        self._fut_vol_marks: list = []          # (minute, cumulative futures volume) for the breakout-volume ratio
        self.capital = CapitalManager(self.connector, get_ledger())
        self.capital.apply(self.order_manager.mode)
        self._recon_strikes = 0
        self._startup_safety_checks()

        self._bootstrap_day_context()

    # ------------------------------------------------------------------
    # REAL DATA BOOTSTRAP: PDH/PDL, today's 1-min candles (ORB), VWAP, VIX, expiry
    # ------------------------------------------------------------------
    def _bootstrap_day_context(self):
        eng = self.index_engine
        eng.is_expiry_day = self.instruments.is_expiry_day()
        now = datetime.now()
        today_open = now.replace(hour=9, minute=15, second=0, microsecond=0)
        if self.connector:
            daily = self.connector.get_candles("NSE", NIFTY_INDEX_TOKEN, "ONE_DAY", now - timedelta(days=45), now)
            prev = [d for d in daily if d["timestamp"].date() < now.date()]
            if prev:
                eng.set_previous_day(prev[-1]["high"], prev[-1]["low"])
                self.weekly.set_daily_closes([d["close"] for d in prev])
            bars = self.connector.get_candles("NSE", NIFTY_INDEX_TOKEN, "ONE_MINUTE", today_open, now) if now > today_open else []
            cur_min = now.replace(second=0, microsecond=0)
            bars = [b for b in bars if b["timestamp"] < cur_min]
            vw_series = {}
            if self.nifty_fut and bars:                 # rebuild today's VWAP series from futures 1m candles
                fut = {b["timestamp"]: b for b in self.connector.get_candles(
                    "NFO", self.nifty_fut["token"], "ONE_MINUTE", today_open, now)}
                pv = vv = 0.0
                for b in bars:
                    f = fut.get(b["timestamp"])
                    if f and f["volume"] > 0:
                        pv += (f["high"] + f["low"] + f["close"]) / 3 * f["volume"]; vv += f["volume"]
                        vw_series[b["timestamp"]] = pv / vv - (f["close"] - b["close"])
            eng.load_today_candles(bars, vw_series)
            self.aggregator.history_1m.extend(bars)
            self._refresh_vwap_vix()
            logger.info(f"✅ Day context: PDH {eng.pdh} | PDL {eng.pdl} | ORB {eng.orb_low}-{eng.orb_high} | "
                        f"VWAP(fut) {eng.vwap} | VIX {eng.india_vix} | expiry day {eng.is_expiry_day} | "
                        f"{len(bars)} 1m bars replayed")
        else:
            try:
                import yfinance as yf
                d = yf.download("^NSEI", period="10d", interval="1d", progress=False)
                if len(d) >= 2:
                    if hasattr(d.columns, "levels"):
                        d.columns = [c[0] for c in d.columns]
                    eng.set_previous_day(float(d["High"].iloc[-2]), float(d["Low"].iloc[-2]))
            except Exception as e:
                logger.warning(f"yfinance PDH/PDL bootstrap failed: {e}")

    def _refresh_vwap_vix(self):
        if not self.connector:
            return
        req = {"NSE": [INDIA_VIX_TOKEN]}
        if self.nifty_fut:
            req["NFO"] = [self.nifty_fut["token"]]
        q = self.connector.get_quotes(req, mode="FULL")
        vix = q.get(INDIA_VIX_TOKEN, {}).get("ltp")
        self.index_engine.set_vix(float(vix) if vix else None)
        if self.nifty_fut:
            fq = q.get(self.nifty_fut["token"], {})
            fut_ltp, fut_vwap = float(fq.get("ltp") or 0), float(fq.get("avgPrice") or 0)
            cum = float(fq.get("tradeVolume") or 0)
            if cum > 0:
                today = datetime.now().date()
                self._fut_vol_marks = [m for m in self._fut_vol_marks if m[0].date() == today][-400:]
                self._fut_vol_marks.append((datetime.now(), cum))
            spot = (self.aggregator.cur_1m or (self.aggregator.history_1m[-1] if self.aggregator.history_1m else {})).get("close")
            # Future trades at a premium -> shift futures VWAP onto spot scale
            if fut_ltp > 0 and fut_vwap > 0 and spot:
                # smooth the futures-spot basis (a per-minute basis made VWAP jump ~9 pts)
                self._basis = [x for x in getattr(self, "_basis", []) if x[0] == datetime.now().date()][-60:]
                self._basis.append((datetime.now().date(), fut_ltp - spot))
                basis = sum(x[1] for x in self._basis) / len(self._basis)
                self.index_engine.set_vwap(fut_vwap - basis)

    # ------------------------------------------------------------------
    def on_1m_candle(self, candle_1m: dict):
        if getattr(self.stream, "is_market_closed", False):
            return
        try:
            self._refresh_vwap_vix()
        except Exception as e:
            logger.debug(f"VWAP/VIX refresh: {e}")
        spot = candle_1m["close"]
        ts = candle_1m["timestamp"]
        if ts.minute % 5 == 4:
            try:
                self.oi_flow.refresh(spot)
            except Exception as e:
                logger.debug(f"OI flow refresh: {e}")
        if self.order_manager.active_position is not None:
            self.order_manager.update_position_state(current_spot=spot, current_time=candle_1m["timestamp"])
        try:                                                   # engine 2: weekly spread (own slot, own budget)
            close_t = candle_1m["timestamp"].replace(tzinfo=None) + timedelta(minutes=1)
            self.weekly.manage(close_t)
            self.weekly.try_enter(spot, self.index_engine.india_vix, close_t)
        except Exception as e:
            logger.error(f"Weekly spread engine error: {e}", exc_info=True)

        signal = self.index_engine.process_candle(candle_1m, strategy_mode=self.order_manager.current_strategy_mode)
        if not signal or not self.order_manager.can_open_new_trade():
            return
        ctx = {"oi": self.oi_flow.state.get("note"), "fii": self.oi_flow.fii.get("note"),
               "vol": self._breakout_volume_note()}
        if signal["signal"] == "HEDGED_SELLING":
            logger.info(f"💡 [SIGNAL] {signal['structure']} | {self.index_engine.last_decision} | OI: {ctx['oi']}")
            if self.order_manager.place_hedged_selling_order(spot_entry=signal["spot_entry"], structure=signal["structure"],
                                                             short_strike=signal.get("short_strike")):
                self.order_manager.active_position["context"] = ctx
        elif signal["signal"] in ("BUY_CE", "BUY_PE"):
            opt = signal["signal"][-2:]
            logger.info(f"💡 [SIGNAL] {signal['signal']} | {self.index_engine.last_decision} | OI: {ctx['oi']} | FII: {ctx['fii']}")
            if not self.oi_flow.confirms(opt):
                logger.info(f"⛔ {opt} blocked by OI flow ({self.oi_flow.state.get('bias')}) [OI_FILTER_MODE=CONFIRM]")
                return
            if self.order_manager.place_option_buy_order(option_type=opt, spot_entry=signal["spot_entry"],
                                                         spot_sl=signal["spot_sl"], strategy=signal["strategy"]):
                self.order_manager.active_position["context"] = ctx

    # ------------------------------------------------------------------
    # SAFETY
    # ------------------------------------------------------------------
    def _alert(self, msg: str):
        logger.critical("🚨 " + msg)
        stamp = datetime.now().strftime("%H:%M:%S")
        self.alerts = ([f"{stamp} {msg}"] + self.alerts)[:10]

    def _halt_all(self, reason: str):
        self.order_manager.kill_switch_active = True
        self.order_manager.is_paused = True
        self.stock_engine.is_paused = True
        if getattr(self, "weekly", None):
            self.weekly.paused = True
        get_ledger().global_halt = True
        self._alert(f"ALL TRADING HALTED: {reason}")

    def _startup_safety_checks(self):
        off = datetime.now().astimezone().utcoffset()
        if off != timedelta(hours=5, minutes=30):
            self._alert(f"PC timezone is UTC{off}, not IST (UTC+05:30) — every trading window would be wrong. "
                        f"Forced PAPER mode. Set Windows time zone to India Standard Time.")
            self.order_manager.toggle_trading_mode("PAPER_TRADING")
        if self.order_manager.mode == "LIVE_TRADING" and not Config.LIVE_TRADING_ENABLED:
            self._alert("TRADING_MODE=LIVE but Config.LIVE_TRADING_ENABLED is False -> forced PAPER (hard lock).")
            self.order_manager.mode = "PAPER_TRADING"
            get_ledger().set_mode("PAPER_TRADING")
        if self.order_manager.mode == "LIVE_TRADING":
            self._reconcile(startup=True)

    def _expected_positions(self) -> dict:
        exp = dict(self.order_manager.expected_broker_positions())
        weekly = getattr(self, "weekly", None)
        if weekly:
            for sym, q in weekly.expected_broker_positions().items():
                exp[sym] = exp.get(sym, 0) + q
        if self.order_manager.mode == "LIVE_TRADING":
            for p in self.stock_engine.positions.values():
                exp[p["symbol"]] = exp.get(p["symbol"], 0) + (p["qty"] if p["side"] == "LONG" else -p["qty"])
        return {k: v for k, v in exp.items() if v}

    def _reconcile(self, startup: bool = False):
        """LIVE only: broker net positions must equal what the bot believes it holds."""
        if self.order_manager.mode != "LIVE_TRADING" or not self.connector:
            self._recon_strikes = 0
            return
        rows = self.connector.get_real_positions()
        broker = {}
        for r in rows or []:
            q = int(float(r.get("netqty") or 0))
            if q and str(r.get("producttype", "")).upper() in ("INTRADAY", "MIS", "CARRYFORWARD", "NRML", ""):
                broker[r.get("tradingsymbol")] = broker.get(r.get("tradingsymbol"), 0) + q
        expected = self._expected_positions()
        if broker == expected:
            self._recon_strikes = 0
            return
        if startup:
            self._halt_all(f"Broker already has open intraday positions the bot doesn't know: {broker}. "
                           f"Close them in the Angel One app, then restart.")
            return
        self._recon_strikes += 1                      # 2 strikes: tolerate order-book lag right after a fill
        if self._recon_strikes >= 2:
            self._halt_all(f"Position mismatch. Broker {broker} vs bot {expected}. Check the Angel One app NOW.")

    async def safety_loop(self):
        """Disaster stop every 2 s; LIVE reconciliation every RECONCILE_SECONDS."""
        last_recon = last_weekly = 0.0
        while True:
            try:
                if self.order_manager.active_position is not None:
                    await asyncio.to_thread(self.order_manager.fast_check)
                if self.weekly.position and asyncio.get_running_loop().time() - last_weekly >= 10:
                    last_weekly = asyncio.get_running_loop().time()
                    await asyncio.to_thread(self.weekly.manage, datetime.now())
                now = asyncio.get_running_loop().time()
                if now - last_recon >= Config.RECONCILE_SECONDS:
                    last_recon = now
                    await asyncio.to_thread(self._reconcile)
            except Exception as e:
                logger.error(f"Safety loop error: {e}", exc_info=True)
            await asyncio.sleep(2)

    # ------------------------------------------------------------------
    # DAILY PRE-MARKET JOB: fresh login, fresh instruments & day context, forecast
    # ------------------------------------------------------------------
    def _premarket_prep(self):
        logger.info("🌅 Pre-market prep: re-login, instruments, day context, FII, forecast")
        if self.connector:
            self.connector.relogin()
        self.instruments.load()
        self.nifty_fut = self.instruments.nifty_future()
        self.index_engine.reset_day()
        self.index_engine.pdh = self.index_engine.pdl = None
        self._bootstrap_day_context()
        try:
            self.oi_flow.load_fii()
        except Exception as e:
            logger.warning(f"FII load: {e}")
        self.capital.apply(self.order_manager.mode)
        self.forecast.generate()

    def _check_market_open(self):
        """09:20: is NSE actually trading today? (holiday guard for an always-on bot)"""
        if not self.connector:
            return
        q = self.connector.get_quotes({"NSE": [NIFTY_INDEX_TOKEN]}, mode="FULL").get(NIFTY_INDEX_TOKEN, {})
        feed = str(q.get("exchFeedTime", ""))
        open_today = datetime.now().strftime("%d-%b-%Y") in feed
        self.stream.is_market_closed = not open_today
        self.stream.market_status = "NSE_LIVE" if open_today else "NSE_HOLIDAY"
        self.stream.market_status_desc = "NSE live" if open_today else f"NSE closed today (last feed {feed})"
        logger.info(f"🏛️ Market status check: {'OPEN' if open_today else 'CLOSED / HOLIDAY'}")

    async def daily_jobs(self):
        try:                                     # forecast right away on start-up
            await asyncio.to_thread(self.forecast.generate)
        except Exception as e:
            logger.warning(f"Startup forecast: {e}")
        while True:
            now = datetime.now()
            today, t = now.date(), now.time()
            try:
                if now.weekday() < 5:
                    if dtime(8, 50) <= t < dtime(9, 15) and self._prep_done != today:
                        self._prep_done = today
                        await asyncio.to_thread(self._premarket_prep)
                    if dtime(9, 10) <= t < dtime(9, 30) and self._refresh_done != today:
                        self._refresh_done = today
                        await asyncio.to_thread(self.forecast.generate)
                    if dtime(9, 20) <= t < dtime(10, 0) and self._status_checked != today:
                        self._status_checked = today
                        await asyncio.to_thread(self._check_market_open)
            except Exception as e:
                logger.error(f"Daily job error: {e}", exc_info=True)
            await asyncio.sleep(20)

    def _breakout_volume_note(self) -> str:
        """Futures volume of the last 5 min vs today's average 5 min (context, not a filter)."""
        marks = self._fut_vol_marks
        if len(marks) < 12:
            return "fut vol ratio n/a"
        last5 = marks[-1][1] - marks[-6][1]
        mins = max((marks[-1][0] - marks[0][0]).total_seconds() / 60.0, 1.0)
        avg5 = (marks[-1][1] - marks[0][1]) / mins * 5
        return f"fut vol ratio {last5 / avg5:.1f}x" if avg5 > 0 else "fut vol ratio n/a"

    async def run(self):
        print("\n" + "=" * 78)
        print("  🇮🇳 SD_ALGO_2 - NIFTY OPTIONS (BUY + HEDGED SELL) + STOCK INTRADAY 🇮🇳")
        print("=" * 78)
        print(f"  Broker / Mode    : {Config.BROKER} | {self.order_manager.mode}")
        print(f"  Capital buckets  : Sell ₹{Config.CAPITAL_OPTIONS_SELL:,.0f} | Buy (cash) ₹{Config.CAPITAL_OPTIONS_BUY:,.0f} | "
              f"Stocks ₹{Config.CAPITAL_STOCKS_MIS:,.0f}")
        print(f"  Risk             : Options ₹{Config.MAX_DAILY_LOSS_INR:.0f}/day | Stocks ₹{Config.STOCK_MAX_DAILY_LOSS_INR:.0f}/day | "
              f"Bot ₹{Config.MAX_DAILY_LOSS_TOTAL_INR:.0f}/day | Month ₹{Config.MAX_MONTHLY_LOSS_INR:.0f}")
        print(f"  Dashboard        : 👉 http://{Config.DASHBOARD_HOST}:{Config.DASHBOARD_PORT}/")
        print("=" * 78 + "\n")
        await asyncio.gather(self.stream.start(), self.stock_engine.run(), self.daily_jobs(), self.safety_loop())


if __name__ == "__main__":
    bot = MasterAlgoBot()
    try:
        asyncio.run(bot.run())
    except KeyboardInterrupt:
        logger.info("Shutdown requested.")
