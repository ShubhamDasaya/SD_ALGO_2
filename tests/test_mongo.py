"""
===============================================================================
TEST MONGODB INTEGRATION & RESILIENCE
===============================================================================
Verifies:
  1. MongoDB connectivity with provided credentials and URL.
  2. Inserting and querying trade journal documents.
  3. Saving and restoring active positions.
  4. Saving and restoring premarket forecasts.
  5. Graceful fallback when MongoDB is unavailable.
===============================================================================
"""

import os
import sys
import unittest
from datetime import datetime, date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import Config
from database import get_db, MongoDatabase


class TestMongoIntegration(unittest.TestCase):
    def setUp(self):
        self.db = get_db()
        if not self.db.is_connected():
            self.skipTest("MongoDB Atlas cluster not reachable (check Atlas IP whitelist). Running offline fallback.")

    def test_connection_ping(self):
        """Verify cluster connection with fixed URI and DB name."""
        self.assertTrue(self.db.is_connected(), "MongoDB should be connected to Atlas cluster.")
        self.assertTrue(self.db.ping(), "Ping command should succeed.")

    def test_trade_record_and_query(self):
        """Verify trade journal insertion and retrieval."""
        test_sym = f"TEST_NIFTY_{int(datetime.now().timestamp())}"
        today_str = date.today().strftime("%Y-%m-%d")
        trade_data = {
            "date": today_str,
            "time": "10:30:00",
            "mode": "PAPER_TRADING",
            "engine": "OPTIONS",
            "symbol": test_sym,
            "type": "OPTION_BUYING",
            "side": "BUY",
            "qty": 65,
            "entry": 120.0,
            "exit": 145.0,
            "gross_pnl": 1625.0,
            "charges": 70.0,
            "net_pnl": 1555.0,
            "reason": "TEST_PROFIT_LADDER",
        }
        ok = self.db.record_trade(trade_data)
        self.assertTrue(ok, "Trade record insertion should return True.")

        # Query back
        trades = self.db.get_journal_trades(mode="PAPER_TRADING", day=date.today())
        matching = [t for t in trades if t.get("symbol") == test_sym]
        self.assertGreaterEqual(len(matching), 1, "Should retrieve the inserted trade.")
        self.assertEqual(matching[0]["net_pnl"], 1555.0)

        # Cleanup test doc
        self.db.db["trade_journal"].delete_many({"symbol": test_sym})

    def test_active_position_lifecycle(self):
        """Verify saving, loading, and clearing active positions."""
        test_key = "test_pos_key"
        pos_data = {
            "symbol": "NIFTY26NOV24500CE",
            "qty": 65,
            "entry": 100.0,
            "stop_inr": 780.0,
            "est_charges": 70.0,
        }
        # 1. Save
        saved = self.db.save_active_position(test_key, pos_data)
        self.assertTrue(saved, "Saving active position should return True.")

        # 2. Load
        loaded = self.db.load_active_position(test_key)
        self.assertIsNotNone(loaded, "Should load active position.")
        self.assertEqual(loaded.get("symbol"), "NIFTY26NOV24500CE")
        self.assertEqual(loaded.get("stop_inr"), 780.0)

        # 3. Clear
        cleared = self.db.clear_active_position(test_key)
        self.assertTrue(cleared, "Clearing active position should return True.")
        self.assertIsNone(self.db.load_active_position(test_key), "Position should be cleared.")

    def test_forecast_persistence(self):
        """Verify saving and retrieving premarket forecasts."""
        test_date = "9999-12-31"
        forecast_payload = {
            "for_date": test_date,
            "generated_at": "08:50:00",
            "levels": {"pdh": 25000, "pdl": 24800},
            "readiness": {"label": "BUY_CONFIRMED", "score": 85},
        }
        saved = self.db.save_forecast(test_date, forecast_payload)
        self.assertTrue(saved, "Saving forecast should return True.")

        loaded = self.db.load_forecast(test_date)
        self.assertIsNotNone(loaded, "Should load forecast.")
        self.assertEqual(loaded.get("readiness", {}).get("label"), "BUY_CONFIRMED")

        # Cleanup test forecast
        self.db.db["daily_forecasts"].delete_one({"for_date": test_date})

    def test_offline_fallback_resilience(self):
        """Ensure MongoDatabase with invalid URI does not raise exceptions and returns safe fallbacks."""
        fake_db = MongoDatabase(uri="mongodb://invalid_host:27017/?serverSelectionTimeoutMS=500")
        try:
            self.assertFalse(fake_db.is_connected())
            self.assertFalse(fake_db.record_trade({"symbol": "FAIL"}))
            self.assertEqual(fake_db.get_journal_trades(), [])
            self.assertFalse(fake_db.save_active_position("k", {"a": 1}))
            self.assertIsNone(fake_db.load_active_position("k"))
        finally:
            fake_db.close()


if __name__ == "__main__":
    unittest.main()
