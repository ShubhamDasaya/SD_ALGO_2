"""
===============================================================================
NIFTY MARKET FEED  ->  1-minute candles
===============================================================================
MarketDataStream polls the NIFTY 50 LTP from Angel One once per second and feeds
CandleAggregator, which closes a 1-minute candle on the first tick of the next
minute and calls `on_1m_candle_closed(candle)`.

  * Holiday / before the open: waits (polls the exchange feed time every 30 s)
  * Outside 09:15-15:30: keeps the last price but builds no candles
  * Feed stalled 30 s (expired session): re-login
  * No Angel login at all: random SIMULATED feed for UI demos only — every trade
    (paper or live) is blocked while it runs (OrderManager checks `is_simulated`)
===============================================================================
"""
import asyncio
import logging
import random
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, List, Optional

from config import Config
from instruments import NIFTY_INDEX_TOKEN

logger = logging.getLogger("DataStream")
IST = timezone(timedelta(hours=5, minutes=30))
SESSION_OPEN, SESSION_CLOSE = datetime.strptime("09:15", "%H:%M").time(), datetime.strptime("15:30", "%H:%M").time()


class CandleAggregator:
    """Builds 1-minute OHLC candles from ticks."""

    def __init__(self, on_1m_candle_closed: Optional[Callable[[dict], None]] = None):
        self.on_1m_closed = on_1m_candle_closed
        self.cur_1m: Optional[dict] = None
        self.history_1m: List[dict] = []

    def on_tick(self, ltp: float, vol: int = 0, tick_time: Optional[datetime] = None):
        tick_time = tick_time or datetime.now(IST)
        minute = tick_time.replace(second=0, microsecond=0)
        cur = self.cur_1m
        if cur is not None and cur["timestamp"] == minute:
            cur["high"], cur["low"], cur["close"] = max(cur["high"], ltp), min(cur["low"], ltp), ltp
            cur["volume"] += vol
            return
        if cur is not None:                                    # previous minute is complete
            self.history_1m.append(cur)
            self.history_1m = self.history_1m[-2000:]
            if self.on_1m_closed:
                try:
                    self.on_1m_closed(dict(cur))
                except Exception as e:
                    logger.error(f"on_1m_candle_closed failed: {e}", exc_info=True)
        self.cur_1m = {"timestamp": minute, "open": ltp, "high": ltp, "low": ltp, "close": ltp, "volume": vol}


class MarketDataStream:
    def __init__(self, aggregator: CandleAggregator, broker: str = Config.BROKER):
        self.aggregator = aggregator
        self.broker = broker.upper()
        self.is_running = False
        self.is_market_closed = False
        self.is_simulated = False
        self.last_tick_time = 0.0
        self.market_status = "INITIALIZING"
        self.market_status_desc = ""
        self.market_feed_time = ""

    # ------------------------------------------------------------------
    @staticmethod
    def _nifty_quote(connector) -> dict:
        q = connector.get_quotes({"NSE": [NIFTY_INDEX_TOKEN]}, mode="FULL")
        return q.get(NIFTY_INDEX_TOKEN, {})

    async def _wait_for_session(self, connector):
        """Blocks while the exchange feed is not from today (holiday / weekend / pre-open)."""
        while self.is_running:
            info = await asyncio.to_thread(self._nifty_quote, connector)
            feed = str(info.get("exchFeedTime", ""))
            self.market_feed_time = feed
            if not feed or datetime.now().strftime("%d-%b-%Y") in feed:
                self.is_market_closed = False
                return
            if not self.is_market_closed:
                logger.warning(f"🏖️ NSE not trading today yet (last feed {feed}). Waiting...")
                if info.get("ltp"):
                    self.aggregator.on_tick(float(info["ltp"]), 0)   # resting price for the chart header
            self.is_market_closed = True
            self.market_status = "NSE_HOLIDAY"
            self.market_status_desc = f"NSE closed (last feed {feed})"
            await asyncio.sleep(30)

    async def _angel_feed(self, connector):
        await self._wait_for_session(connector)
        self.market_status, self.market_status_desc = "NSE_LIVE", "NSE live"
        logger.info("✅ NIFTY feed live (Angel One, 1 s polling)")
        fails = 0
        while self.is_running:
            now = datetime.now()
            in_session = now.weekday() < 5 and SESSION_OPEN <= now.time() <= SESSION_CLOSE
            try:
                ltp = await asyncio.to_thread(connector.get_ltp, "NSE", "Nifty 50", NIFTY_INDEX_TOKEN)
            except Exception as e:
                ltp = 0.0
                logger.debug(f"LTP poll failed: {e}")
            if ltp > 0:
                fails = 0
                self.last_tick_time = time.time()
                if in_session:
                    self.aggregator.on_tick(ltp, 0)
            else:
                fails += 1
                if fails % 30 == 0:                              # ~30 s without a price
                    self.market_status_desc = "Feed stalled - re-logging in"
                    logger.warning("⚠️ NIFTY feed stalled for 30 s - re-login to Angel One")
                    await asyncio.to_thread(connector.relogin)
            await asyncio.sleep(1.0)

    async def _simulated_feed(self, base_price: float = 25000.0):
        """UI demo only. Trading is blocked while this runs."""
        self.is_simulated = True
        self.market_status = "SIMULATED"
        self.market_status_desc = "SIMULATED random feed - not real market data, trading blocked"
        logger.warning("⚠️ No broker session: SIMULATED random feed (trading blocked)")
        price = base_price
        while self.is_running:
            price = round(price + random.gauss(0.0, 1.2), 2)
            self.aggregator.on_tick(price, 0)
            await asyncio.sleep(0.5)

    async def start(self):
        self.is_running = True
        connector = None
        if self.broker == "ANGEL_ONE":
            from angel_connector import get_shared_connector
            connector = get_shared_connector()
        if connector is None:
            await self._simulated_feed()
            return
        while self.is_running:                     # never let a feed error kill the bot
            try:
                await self._angel_feed(connector)
            except Exception as e:
                self.market_status_desc = f"Feed error: {e}"
                logger.error(f"NIFTY feed error: {e} - retrying in 5 s", exc_info=True)
                await asyncio.sleep(5)

    def stop(self):
        self.is_running = False
