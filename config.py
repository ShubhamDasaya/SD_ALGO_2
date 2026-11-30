"""
===============================================================================
SD_ALGO_2 - CONFIGURATION  (every tunable number lives here)
===============================================================================
Three engines on ~₹50k (pledged holdings + cash):
  1. NIFTY option BUYING  - VWAP trend-day ORB breakout, trailing exits     (ON)
  2. NIFTY option SELLING - hedged spreads, research mode only              (OFF)
  3. STOCK intraday (MIS) - gainers/losers + VWAP / PDH-PDL / 15m ORB       (ON, paper first)
Evidence for every strategy number: docs/STRATEGY_REPORT.md
Safety design and known risks:      docs/AUDIT.md
Secrets come from config.env (see config.env.example); defaults below are fallbacks.
===============================================================================
"""
import os
from datetime import time


def _load_env_file():
    """KEY=VALUE lines from config.env into the environment. ' #' starts a comment."""
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.env")
    if not os.path.exists(env_path):
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            value = value.split(" #")[0].strip()          # a '#' inside a value is kept
            os.environ[key.strip()] = value


_load_env_file()


class Config:
    # =========================================================================
    # 1. BROKER & MODE
    # =========================================================================
    BROKER = os.getenv("ALGO_BROKER", "ANGEL_ONE")             # only ANGEL_ONE is supported
    ENVIRONMENT = os.getenv("TRADING_MODE", "PAPER_TRADING")   # PAPER_TRADING | LIVE_TRADING

    ANGEL_API_KEY = os.getenv("API_KEY", "0X8BOWCU")
    ANGEL_CLIENT_CODE = os.getenv("CLIENT_CODE", "S867615")
    ANGEL_PIN = os.getenv("PIN", "8153")
    ANGEL_TOTP_SECRET = os.getenv("TOTP_SECRET", "QAJTI3YIFY6JZ2ZML4ROD2UPWQ")

    # =========================================================================
    # 1B. MONGODB ATLAS DATABASE
    # =========================================================================
    MONGODB_URI = os.getenv("MONGODB_URI", "")
    MONGODB_DB_NAME = os.getenv("MONGODB_DB_NAME", "shubham2001sd_db_user")
    USE_MONGODB = os.getenv("USE_MONGODB", "true").lower() in ("true", "1", "yes")

    # HARD LOCK: real-money trading is impossible unless this is True (dashboard / config.env can't override).
    # 2-year live simulation (backtest/live_sim.py): no strategy here is profitable after costs yet -> keep False.
    LIVE_TRADING_ENABLED = False
    OPTIONS_ENABLED = True
    ALLOW_SIMULATED_PAPER = False      # never trade (even paper) on the random fallback feed

    # =========================================================================
    # 2. CHARGES (used for paper P&L and the daily charge budget)
    # =========================================================================
    BROKERAGE_PER_ORDER = 20.0         # options: ₹20 per executed order
    STT_SELL_PERCENT = 0.0015          # 0.15% on option sell premium (Budget 2026, from 1-Apr-2026)
    NSE_TURNOVER_PERCENT = 0.0003503   # NSE options transaction charge on premium
    GST_PERCENT = 0.18                 # on brokerage + exchange + SEBI charges
    STAMP_DUTY_BUY_PERCENT = 0.00003   # on buy turnover
    SEBI_TURNOVER_PERCENT = 0.000001   # ₹10 per crore
    REALISTIC_SLIPPAGE_PTS = 1.0       # per option leg, both sides together

    EQ_BROKERAGE_PER_ORDER = 20.0      # stocks: min(₹20, 0.1%) per order — verify with your plan
    EQ_BROKERAGE_PCT = 0.001
    EQ_STT_SELL_PCT = 0.00025          # 0.025% intraday sell side
    EQ_EXCHANGE_PCT = 0.0000297
    EQ_STAMP_BUY_PCT = 0.00003

    # =========================================================================
    # 3. CAPITAL  (execution/capital.py recomputes the ₹ values below from real funds:
    #    at start-up and 08:50 daily. The numbers written here are only the fallbacks.)
    # =========================================================================
    PAPER_CASH = 15000.0               # paper: trading cash (option premium needs cash)
    PAPER_PLEDGE_MARGIN = 50000.0      # paper: margin from pledging ~₹83k holdings
    RISK_PER_TRADE_PCT = 1.2           # option trade risk  = 1.2% of equity ...
    STOCK_RISK_PER_TRADE_PCT = 0.6     # stock trade risk   = 0.6% ...
    DAILY_LOSS_PCT = 1.4               # bot & options day cap
    STOCK_DAILY_LOSS_PCT = 1.2
    MONTHLY_LOSS_PCT = 10.0
    ABS_MAX_RISK_PER_TRADE = 600.0     # ... but never above YOUR absolute limits (raise them yourself)
    STOCK_ABS_MAX_RISK_PER_TRADE = 300.0
    ABS_MAX_DAILY_LOSS = 700.0
    ABS_MAX_MONTHLY_LOSS = 5000.0
    STOCK_ONLY_MIN_EQUITY = 10000.0
    STOCK_ONLY_FULL_LOSSES = 2
    STOCK_ONLY_ABS_MAX_DAILY_LOSS = 700.0
    STOCK_MAX_CHARGES_PER_TRADE = 35.0
    SELL_WEEKLY_RISK_PCT = 3.5         # weekly spread stop budget = 3.5% of equity ...
    ABS_MAX_SELL_WEEKLY_LOSS = 2300.0  # ... capped at the ₹2.3k you chose
    STOCK_MARGIN_SHARE = 0.3           # share of pledge margin for stock MIS (rest = option selling)
    MIN_EQUITY_TO_TRADE = 20000.0      # below this, no new trades
    MAX_LOTS_CAP = 3                   # option buying: lots come from the risk budget, never above this
    # Option BUYING premium is paid in CASH (pledged collateral cannot pay premium).
    TOTAL_PORTFOLIO_CAPITAL = 50000.0  # display only
    CAPITAL_OPTIONS_BUY = 15000.0      # cash bucket: 1 ATM NIFTY lot ≈ ₹9-14k
    CAPITAL_OPTIONS_SELL = 35000.0     # margin bucket for spreads (selling is OFF)
    CAPITAL_STOCKS_MIS = 15000.0       # margin bucket for stock intraday
    LOT_SIZE = 65                      # fallback; the real lot size is read from the scrip master
    MAX_LOTS = 1

    # =========================================================================
    # 4. RISK LIMITS  (realized losses + OPEN worst-case risk, see execution/risk_ledger.py)
    # =========================================================================
    MAX_DAILY_LOSS_TOTAL_INR = 700.0   # whole bot per day (your limit: ₹500-700)
    MAX_DAILY_LOSS_INR = 700.0         # options engine per day
    STOCK_MAX_DAILY_LOSS_INR = 600.0   # stock engine per day
    MAX_MONTHLY_LOSS_INR = 5000.0      # whole bot per month -> halt
    DAILY_CHARGE_BUDGET_INR = 200.0    # no new trade once today's broker charges would exceed this
    MAX_TRADES_PER_DAY = 3             # options
    MAX_CONSECUTIVE_LOSSES = 1         # options: first losing trade = done for the day
    RECONCILE_SECONDS = 60             # LIVE: broker positions vs bot, every 60 s

    # =========================================================================
    # 5. SESSION (office schedule)
    # =========================================================================
    SESSION_START_TIME = time(10, 0)   # options may open trades from here ...
    LAST_NEW_ENTRY_TIME = time(14, 15) # ... until here (engine windows below are narrower)
    FORCE_EOD_SQUAREOFF = time(14, 45) # every options position closed

    # =========================================================================
    # 6. ENGINE 1 - OPTION BUYING  "VWAP Trend-Day ORB Breakout" (3-month backtest)
    #    5m close beyond the 09:15-10:00 range, right side of VWAP, >=75% of today's
    #    1m closes on that side of VWAP, strong bar close, not stuck at PDH/PDL.
    #    Exit: SL = min(₹ risk, structure), then the profit ladder below (no fixed target).
    # =========================================================================
    DEFAULT_STRATEGY_MODE = "HYBRID"   # HYBRID | BUY_ONLY | SELL_ONLY (selling also needs SELL_MODE)
    ORB_PERIOD_MINUTES = 45            # 09:15-10:00 opening range
    BUY_SIGNAL_TF_MIN = 5
    BUY_ENTRY_START = time(10, 0)
    BUY_ENTRY_END = time(13, 30)
    BUY_MAX_ORB_SPAN_PTS = 160.0       # skip day if range > max(this, 0.65 x implied day move)
    BUY_ORB_SPAN_IDM_MULT = 0.65       # implied day move = spot x VIX/100 / sqrt(252)
    BUY_PDH_PDL_BUFFER_PTS = 20.0      # no CE just under PDH, no PE just above PDL
    BUY_VWAP_TREND_MIN = 0.75
    BUY_BAR_CLOSE_STRENGTH = 0.65      # CE close in top 35% of the bar (PE bottom 35%)
    BUY_SPOT_SL_BUFFER_PTS = 10.0      # spot invalidation beyond max(ORB edge, VWAP)
    BUY_RISK_PER_TRADE_INR = 600.0     # premium SL pts = min(600 / qty, structure)
    # PROFIT LADDER (strategy/exits.py), steps = (best profit in R -> stop moves to R):
    #   +0.5R -> stop -0.5R (half the loss) | +1R -> break-even incl. charges | +2R -> +1R | +4R -> +3.5R
    #   then trail 0.5R below the peak. 3-month backtest: +₹10.9k (old ratchet +₹9.7k), smaller avg loss.
    BUY_LADDER = ((0.5, -0.5), (1.0, 0.0), (2.0, 1.0), (4.0, 3.5))
    BUY_LADDER_TRAIL = 0.5
    BUY_DISASTER_STOP_R = 1.6          # checked every 2 s; normal SL is on 1-min closes (as backtested)
    BUYING_THETA_TIMEOUT_MINS = 0      # 0 = off (backtest was better without it)
    STRIKE_SELECTION_MODE = "ATM"      # ATM | ITM_1
    BUY_MIN_PREMIUM = 40.0
    BUY_MAX_PREMIUM = 250.0
    BUY_OTM_FALLBACK_STRIKES = 2       # ATM too costly for the cash bucket -> up to 2 strikes OTM
    OI_FILTER_MODE = "OFF"             # option-chain OI flow: OFF (context + journal) | CONFIRM

    # =========================================================================
    # 7. ENGINE 2 - HEDGED OPTION SELLING  (OFF: lost money after charges in the backtest)
    # =========================================================================
    SELL_MODE = "WEEKLY_SPREAD"        # WEEKLY_SPREAD (engine 2, below) | EXPIRY_SPREAD (research) | OFF
    SELL_ENTRY_START = time(10, 30)
    SELL_ENTRY_END = time(13, 0)
    MAX_INDIA_VIX_FOR_SELLING = 20.0
    SELL_SPREAD_BUF_IDM = 0.3          # short strike beyond the day high/low by 0.3 x IDM
    SELL_QUIET_MIN = 30                # no new day extreme for 30 min
    SELLING_SHORT_OTM_PTS = 100        # min short distance when strikes come from the straddle
    SELL_EM_MULTIPLIER = 1.0
    SELL_WING_WIDTH_PTS = 100          # hedge bought this far beyond the short (always FIRST)
    SELL_MIN_NET_CREDIT_PTS = 8.0
    SELL_PROFIT_TARGET_PCT = 0.70
    SELL_STOP_LOSS_PCT = 1.0           # loss = 100% of credit ...
    SELL_MAX_LOSS_INR = 550.0          # ... capped at ₹550 (+charges stays inside the ₹700 day cap)
    SELL_SHORT_STRIKE_BUFFER_PTS = 15.0

    # --- WEEKLY TREND CREDIT SPREAD (execution/weekly_spread.py) - positional, PAPER until a LIVE pilot ---
    SELL_WEEKLY_ALLOW_LIVE = False      # keep False until the LIVE pilot is done
    SELL_WEEKLY_ENTRY_DTE = 6           # enter when the next expiry is 6 calendar days away
                                        # (Tuesday expiry -> Wednesday; survives any SEBI expiry-day change)
    SELL_WEEKLY_ENTRY_TIME = time(14, 30)
    SELL_WEEKLY_EM_MULT = 0.8           # short strike 0.8 x expected move from spot
    SELL_WEEKLY_WING_PTS = 200
    SELL_WEEKLY_MIN_CREDIT = 5.0        # pts
    SELL_WEEKLY_STOP_X_CREDIT = 0.7     # initial stop = 0.7 x credit ...
    SELL_WEEKLY_MAX_LOSS_INR = 2300.0   # ... never more than this (recomputed by capital.py)
    SELL_WEEKLY_LADDER = ((0.30, -0.5), (0.45, 0.0), (0.60, 0.30))   # (profit, stop) as fractions of credit
    SELL_WEEKLY_TARGET = 0.85
    SELL_WEEKLY_EXPIRY_EXIT = time(15, 10)

    # =========================================================================
    # 8. ENGINE 3 - STOCK INTRADAY (MIS)
    # =========================================================================
    STOCK_SCAN_TIME = time(9, 31)      # after the first 15-min candle
    STOCK_ENTRY_END = time(11, 0)      # later breakouts lost money in the 1-month replay
    STOCK_SQUAREOFF_TIME = time(14, 45)
    STOCK_POLL_SECONDS = 5
    STOCK_PICKS_PER_SIDE = 5
    STOCK_SCAN_TOP_N = 15
    STOCK_MIN_PRICE = 100.0
    STOCK_MAX_PRICE = 5000.0
    STOCK_MAX_ABS_PCT_CHANGE = 7.0     # skip news / circuit movers
    STOCK_CIRCUIT_BUFFER_PCT = 2.0
    STOCK_MIN_RVOL = 1.5
    STOCK_MIN_TURNOVER_CR = 20.0
    STOCK_SIGNAL_TF_MIN = 5
    STOCK_BAR_VOL_MULT = 1.5           # breakout bar volume vs average 5m bar volume
    STOCK_VWAP_TREND_MIN = 0.75
    STOCK_RISK_PER_TRADE_INR = 300.0
    STOCK_MIN_SL_PCT = 0.3
    STOCK_MAX_SL_PCT = 1.0
    STOCK_TARGET_RR = 0                # 0 = no fixed target (50% at 1R, runner trailed on VWAP)
    STOCK_PARTIAL_AT_R = 1.0
    STOCK_EXIT_MODE = "LADDER"         # LADDER (1-month replay +₹1,347, both halves +) | PARTIAL_VWAP (−₹877)
    STOCK_LADDER = ((0.5, -0.5), (1.0, 0.0), (2.0, 1.0), (4.0, 3.5))
    STOCK_LADDER_TRAIL = 0.5
    STOCK_MIS_LEVERAGE = 5.0           # verify per stock with the broker
    STOCK_MAX_OPEN_POSITIONS = 3       # also limited by the ₹ risk room
    STOCK_MAX_TRADES_PER_DAY = 4
    STOCK_CHARGE_RESERVE_FOR_OPTIONS = 70.0   # stocks leave this much charge budget for one option trade

    # =========================================================================
    # 9. DASHBOARD
    # =========================================================================
    DASHBOARD_HOST = "127.0.0.1"
    DASHBOARD_PORT = int(os.getenv("DASHBOARD_PORT", "5000"))   # also the single-instance lock
