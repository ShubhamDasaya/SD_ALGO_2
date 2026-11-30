"""
===============================================================================
CAPITAL MANAGER - sizes everything from the money actually available
===============================================================================
Equity = trading cash + pledged-collateral margin
    LIVE  : read from Angel One (rmsLimit: availablecash, collateral)
    PAPER : Config.PAPER_CASH + Config.PAPER_PLEDGE_MARGIN + this month's paper P&L
From equity (percentages in config.py), each value then capped by YOUR absolute limit:
    risk per option trade  = min(RISK_PER_TRADE_PCT x equity,   ABS_MAX_RISK_PER_TRADE)
    daily loss caps        = min(DAILY_LOSS_PCT x equity,       ABS_MAX_DAILY_LOSS)
    monthly loss cap       = min(MONTHLY_LOSS_PCT x equity,     ABS_MAX_MONTHLY_LOSS)
    option-buy cash bucket = cash      (premium can only be paid in cash)
    stock margin bucket    = cash + pledge margin when OPTIONS_ENABLED is False (stock-only),
                             else STOCK_MARGIN_SHARE x pledge margin
    option-sell bucket     = rest of the pledge margin
So limits SHRINK automatically after losses (protection) and grow with capital only
up to the absolute caps you set. Lots for option buying are chosen per trade by the
order manager from the risk budget (1 lot today; more only when risk allows).
Runs at start-up and in the 08:50 pre-market job. Bad broker data never enlarges risk.
===============================================================================
"""
import logging
from typing import Optional

from config import Config

logger = logging.getLogger("Capital")


class CapitalManager:
    def __init__(self, connector=None, ledger=None):
        self.conn = connector
        self.ledger = ledger
        self.snapshot: dict = {}

    def _read_funds(self, mode: str) -> Optional[dict]:
        if mode == "LIVE_TRADING":
            if not self.conn:
                return None
            r = self.conn.get_rms_funds() or {}
            cash, coll = float(r.get("available_cash") or 0), float(r.get("collateral") or 0)
            if cash + coll <= 0:
                return None
            return {"cash": cash, "pledge": coll, "source": "Angel One funds"}
        month = self.ledger.monthly_net if self.ledger else 0.0
        return {"cash": Config.PAPER_CASH + min(month, 0.0), "pledge": Config.PAPER_PLEDGE_MARGIN,
                "source": "config PAPER_CASH + PAPER_PLEDGE_MARGIN" + (" (month loss deducted)" if month < 0 else "")}

    def apply(self, mode: str) -> dict:
        funds = self._read_funds(mode)
        if funds is None:
            logger.warning("Capital: broker funds unavailable - keeping the previous limits (never enlarging risk).")
            self.snapshot = dict(self.snapshot, warning="broker funds unavailable")
            return self.snapshot
        cash, pledge = max(funds["cash"], 0.0), max(funds["pledge"], 0.0)
        equity = cash + pledge
        stock_only = not getattr(Config, "OPTIONS_ENABLED", True)
        min_equity = getattr(Config, "STOCK_ONLY_MIN_EQUITY", 10000.0) if stock_only else Config.MIN_EQUITY_TO_TRADE
        if equity < min_equity:
            if self.ledger:
                self.ledger.global_halt = True
            logger.critical(f"🚨 Capital ₹{equity:,.0f} < minimum ₹{min_equity:,.0f} - trading halted")

        def pct(p, cap):
            return round(min(p / 100.0 * equity, cap), 0)

        Config.BUY_RISK_PER_TRADE_INR = pct(Config.RISK_PER_TRADE_PCT, Config.ABS_MAX_RISK_PER_TRADE)
        stock_cap = getattr(Config, "STOCK_ABS_MAX_RISK_PER_TRADE", 300.0)
        Config.STOCK_RISK_PER_TRADE_INR = pct(Config.STOCK_RISK_PER_TRADE_PCT, stock_cap)
        Config.MAX_DAILY_LOSS_TOTAL_INR = pct(Config.DAILY_LOSS_PCT, Config.ABS_MAX_DAILY_LOSS)
        Config.MAX_DAILY_LOSS_INR = Config.MAX_DAILY_LOSS_TOTAL_INR
        Config.STOCK_MAX_DAILY_LOSS_INR = pct(Config.STOCK_DAILY_LOSS_PCT, Config.ABS_MAX_DAILY_LOSS)
        Config.MAX_MONTHLY_LOSS_INR = pct(Config.MONTHLY_LOSS_PCT, Config.ABS_MAX_MONTHLY_LOSS)
        Config.SELL_MAX_LOSS_INR = max(Config.MAX_DAILY_LOSS_INR - 150.0, 0.0)   # intraday spread inside the day cap
        Config.SELL_WEEKLY_MAX_LOSS_INR = pct(Config.SELL_WEEKLY_RISK_PCT, Config.ABS_MAX_SELL_WEEKLY_LOSS)
        Config.CAPITAL_OPTIONS_BUY = round(cash, 0)
        Config.CAPITAL_STOCKS_MIS = round(pledge * Config.STOCK_MARGIN_SHARE, 0)
        Config.CAPITAL_OPTIONS_SELL = round(pledge - Config.CAPITAL_STOCKS_MIS, 0)
        Config.TOTAL_PORTFOLIO_CAPITAL = round(equity, 0)
        if stock_only:                      # everything belongs to the stock engine
            Config.STOCK_RISK_PER_TRADE_INR = round(min(equity * Config.STOCK_RISK_PER_TRADE_PCT / 100.0,
                                                        Config.STOCK_ABS_MAX_RISK_PER_TRADE), 2)
            day_cap = round(min(Config.STOCK_ONLY_FULL_LOSSES * (Config.STOCK_RISK_PER_TRADE_INR
                                                                 + Config.STOCK_MAX_CHARGES_PER_TRADE),
                                Config.STOCK_ONLY_ABS_MAX_DAILY_LOSS), 0)
            Config.STOCK_MAX_DAILY_LOSS_INR = Config.MAX_DAILY_LOSS_TOTAL_INR = day_cap
            Config.CAPITAL_STOCKS_MIS = round(equity, 0)
            Config.CAPITAL_OPTIONS_BUY = Config.CAPITAL_OPTIONS_SELL = 0.0
        self.snapshot = {
            "mode": mode, "source": funds["source"], "equity": round(equity), "cash": round(cash), "pledge": round(pledge),
            "risk_per_trade": Config.BUY_RISK_PER_TRADE_INR, "stock_risk_per_trade": Config.STOCK_RISK_PER_TRADE_INR,
            "day_cap": Config.MAX_DAILY_LOSS_TOTAL_INR, "stock_day_cap": Config.STOCK_MAX_DAILY_LOSS_INR,
            "month_cap": Config.MAX_MONTHLY_LOSS_INR, "buy_cash": Config.CAPITAL_OPTIONS_BUY,
            "stock_margin": Config.CAPITAL_STOCKS_MIS, "sell_margin": Config.CAPITAL_OPTIONS_SELL,
            "weekly_spread_budget": Config.SELL_WEEKLY_MAX_LOSS_INR,
        }
        logger.info(f"💰 Capital ({funds['source']}): equity ₹{equity:,.0f} | risk/trade ₹{Config.BUY_RISK_PER_TRADE_INR:,.0f} | "
                    f"day cap ₹{Config.MAX_DAILY_LOSS_TOTAL_INR:,.0f} | month cap ₹{Config.MAX_MONTHLY_LOSS_INR:,.0f} | "
                    f"buy cash ₹{Config.CAPITAL_OPTIONS_BUY:,.0f} | stock margin ₹{Config.CAPITAL_STOCKS_MIS:,.0f}")
        return self.snapshot
