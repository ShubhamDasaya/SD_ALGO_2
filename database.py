"""
===============================================================================
MONGODB ATLAS DATABASE LAYER - INDIAN OPTION BOT
===============================================================================
Centralized persistence for:
  1. Trade Journal (`trade_journal` collection) - all closed trades, P&L, charges, reasons
  2. Active Positions (`active_positions` collection) - open positions (restart recovery)
  3. Market Forecasts (`daily_forecasts` collection) - premarket analysis & levels
  4. System Events (`system_events` collection) - kill-switch, mode switch, emergency exits

Resilient design:
  * Thread-safe client initialization with server selection timeout (5s).
  * Graceful fallback: If MongoDB is temporarily unreachable or offline, functions return
    safe defaults and allow local file fallbacks to take over without halting trading.
===============================================================================
"""

import logging
import threading
from datetime import datetime, date
from typing import Dict, List, Optional, Any

try:
    import pymongo
    from pymongo import MongoClient
    from pymongo.errors import PyMongoError, ServerSelectionTimeoutError
    PYMONGO_AVAILABLE = True
except ImportError:
    pymongo = None
    MongoClient = None
    PYMONGO_AVAILABLE = False

from config import Config

logger = logging.getLogger("MongoDatabase")


class MongoDatabase:
    _instance: Optional["MongoDatabase"] = None
    _lock = threading.RLock()

    def __init__(self, uri: Optional[str] = None, db_name: Optional[str] = None):
        self.uri = uri or Config.MONGODB_URI
        self.db_name = db_name or Config.MONGODB_DB_NAME
        self.client: Optional[Any] = None
        self.db: Optional[Any] = None
        self._connected = False
        self._init_client()

    def _init_client(self):
        if not PYMONGO_AVAILABLE:
            logger.warning("⚠️ pymongo is not installed. MongoDB persistence disabled.")
            return

        if not self.uri:
            logger.warning("⚠️ MONGODB_URI is not set. MongoDB persistence disabled.")
            return

        try:
            # 5-second timeout ensures network drops won't freeze live trading execution loops
            self.client = MongoClient(
                self.uri,
                serverSelectionTimeoutMS=5000,
                connectTimeoutMS=5000,
                socketTimeoutMS=5000,
                maxPoolSize=20,
            )
            self.db = self.client[self.db_name]
            # Verify connectivity
            self.client.admin.command("ping")
            self._connected = True
            self._ensure_indexes()
            logger.info(f"✅ MongoDB Atlas connected successfully to database: '{self.db_name}'")
        except Exception as e:
            self._connected = False
            logger.warning(f"⚠️ MongoDB connection failed ({e}). Bot will use local fallback.")

    def _ensure_indexes(self):
        """Build useful indexes for fast lookups."""
        try:
            if self.db is not None:
                self.db["trade_journal"].create_index([("date", pymongo.ASCENDING), ("mode", pymongo.ASCENDING)])
                self.db["trade_journal"].create_index([("engine", pymongo.ASCENDING)])
                self.db["trade_journal"].create_index([("created_at", pymongo.DESCENDING)])
                self.db["daily_forecasts"].create_index([("for_date", pymongo.ASCENDING)], unique=True)
                self.db["active_positions"].create_index([("key", pymongo.ASCENDING)], unique=True)
        except Exception as e:
            logger.debug(f"Index creation notice: {e}")

    def is_connected(self) -> bool:
        if not self._connected or not self.client:
            return False
        try:
            self.client.admin.command("ping")
            return True
        except Exception:
            self._connected = False
            return False

    def ping(self) -> bool:
        return self.is_connected()

    def close(self):
        """Close connection cleanly."""
        if self.client:
            try:
                self.client.close()
            except Exception:
                pass
            self._connected = False

    # ------------------------------------------------------------------
    # 1. TRADE JOURNAL
    # ------------------------------------------------------------------
    def record_trade(self, trade_data: Dict[str, Any]) -> bool:
        """Insert a completed trade row into the MongoDB trade_journal collection."""
        if not self.is_connected() or self.db is None:
            return False
        try:
            doc = dict(trade_data)
            if "created_at" not in doc:
                doc["created_at"] = datetime.now()
            self.db["trade_journal"].insert_one(doc)
            logger.debug(f"Trade recorded in MongoDB: {doc.get('symbol')} net: {doc.get('net_pnl')}")
            return True
        except Exception as e:
            logger.error(f"Failed to record trade in MongoDB: {e}")
            return False

    def get_journal_trades(
        self,
        mode: Optional[str] = None,
        year: Optional[int] = None,
        month: Optional[int] = None,
        day: Optional[date] = None,
    ) -> List[Dict[str, Any]]:
        """Retrieve trades from MongoDB matching criteria for restart restoration."""
        if not self.is_connected() or self.db is None:
            return []
        try:
            query: Dict[str, Any] = {}
            if mode:
                query["mode"] = mode
            if day:
                query["date"] = day.strftime("%Y-%m-%d")

            cursor = self.db["trade_journal"].find(query).sort("created_at", pymongo.ASCENDING)
            results = []
            for doc in cursor:
                doc.pop("_id", None)  # Remove internal ObjectId for clean serialization
                if year is not None and month is not None:
                    try:
                        d = datetime.strptime(str(doc["date"]), "%Y-%m-%d").date()
                        if (d.year, d.month) != (year, month):
                            continue
                    except Exception:
                        continue
                results.append(doc)
            return results
        except Exception as e:
            logger.error(f"Failed to fetch trades from MongoDB: {e}")
            return []

    # ------------------------------------------------------------------
    # 2. ACTIVE POSITIONS (RESTART RECOVERY)
    # ------------------------------------------------------------------
    def save_active_position(self, key: str, position_data: Optional[Dict[str, Any]]) -> bool:
        """Save or delete an active position."""
        if not self.is_connected() or self.db is None:
            return False
        try:
            if not position_data:
                self.db["active_positions"].delete_one({"key": key})
                return True
            doc = {
                "key": key,
                "position": position_data,
                "updated_at": datetime.now(),
            }
            self.db["active_positions"].update_one({"key": key}, {"$set": doc}, upsert=True)
            return True
        except Exception as e:
            logger.error(f"Failed to save active position '{key}' in MongoDB: {e}")
            return False

    def load_active_position(self, key: str) -> Optional[Dict[str, Any]]:
        """Load an active position for crash/restart recovery."""
        if not self.is_connected() or self.db is None:
            return None
        try:
            doc = self.db["active_positions"].find_one({"key": key})
            if doc:
                return doc.get("position")
            return None
        except Exception as e:
            logger.error(f"Failed to load active position '{key}' from MongoDB: {e}")
            return None

    def clear_active_position(self, key: str) -> bool:
        """Clear active position upon normal exit."""
        if not self.is_connected() or self.db is None:
            return False
        try:
            self.db["active_positions"].delete_one({"key": key})
            return True
        except Exception as e:
            logger.error(f"Failed to clear active position '{key}' in MongoDB: {e}")
            return False

    # ------------------------------------------------------------------
    # 3. PREMARKET FORECASTS
    # ------------------------------------------------------------------
    def save_forecast(self, for_date: str, forecast_data: Dict[str, Any]) -> bool:
        """Save premarket levels and readiness forecast."""
        if not self.is_connected() or self.db is None:
            return False
        try:
            doc = {
                "for_date": for_date,
                "forecast": forecast_data,
                "saved_at": datetime.now(),
            }
            self.db["daily_forecasts"].update_one({"for_date": for_date}, {"$set": doc}, upsert=True)
            return True
        except Exception as e:
            logger.error(f"Failed to save forecast in MongoDB for {for_date}: {e}")
            return False

    def load_forecast(self, for_date: str) -> Optional[Dict[str, Any]]:
        """Load premarket forecast for a specific date."""
        if not self.is_connected() or self.db is None:
            return None
        try:
            doc = self.db["daily_forecasts"].find_one({"for_date": for_date})
            if doc:
                return doc.get("forecast")
            return None
        except Exception as e:
            logger.error(f"Failed to load forecast from MongoDB for {for_date}: {e}")
            return None

    # ------------------------------------------------------------------
    # 4. SYSTEM / AUDIT EVENTS
    # ------------------------------------------------------------------
    def log_event(self, event_type: str, details: Dict[str, Any]) -> bool:
        """Record audit event (bot startup, kill-switch, emergency square-off)."""
        if not self.is_connected() or self.db is None:
            return False
        try:
            self.db["system_events"].insert_one({
                "event_type": event_type,
                "details": details,
                "timestamp": datetime.now(),
            })
            return True
        except Exception as e:
            logger.debug(f"Could not log event to MongoDB: {e}")
            return False


_DB_INSTANCE: Optional[MongoDatabase] = None


def get_db(uri: Optional[str] = None, db_name: Optional[str] = None) -> MongoDatabase:
    """Thread-safe singleton accessor for MongoDatabase."""
    global _DB_INSTANCE
    if _DB_INSTANCE is None:
        with MongoDatabase._lock:
            if _DB_INSTANCE is None:
                _DB_INSTANCE = MongoDatabase(uri=uri, db_name=db_name)
    return _DB_INSTANCE
