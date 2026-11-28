# SD_ALGO_2 ⚡
### NIFTY 50 Institutional Hybrid Option Trading Bot & Pro Terminal

A high-frequency algorithmic options trading terminal engineered for Indian Markets (NSE NIFTY 50), connected directly to **Angel One SmartAPI** with sub-millisecond execution, zero-latency charts, and Sensibull-grade risk analytics.

---

## 🌟 Key Architecture & Highlights

- **📊 Zero-Delay Real-Time Charting:** Direct Angel One feed using TradingView Lightweight Charts (0s latency, 1M/3M/5M/15M timeframes, 9-EMA, 21-EMA, VWAP, ORB boundaries, and volume scale).
- **⛓️ Sensibull-Grade Option Chain:** Real-time visual Open Interest bars (Call vs Put), Greek delta calculations, ATM straddle pricing, Max Pain, and Put-Call Ratio (PCR).
- **💼 Live Portfolio & Holdings Desk:** Real Angel One equity share delivery holdings (LTP, Invested Value, Current Value, Unrealized P&L) and intraday option derivative positions.
- **🛡️ Strict Risk Shield & Armor:**
  - **₹700/day whole-bot cap on realized loss + OPEN worst-case risk**, ₹5,000/month halt.
  - First options loss ends options for the day (restart-safe), ₹200/day broker-charge budget.
  - 2-second disaster stop, LIVE broker reconciliation, single-instance lock.
  - Auto 14:45 PM intraday square-off.
- **🔄 Dual Trading Modes:** Real-time Paper Trading sandbox and Real Live Broker execution toggle.
- **🚀 Multi-Threaded Asynchronous Architecture:** Zero-blocking HTTP terminal serving telemetry in 3-4ms.

---

## 🧠 Three Engines (all settings in `config.py`)

| Engine | When | Rules (short) |
|---|---|---|
| **NIFTY Option Buying** | 10:00–13:30, trend days | 5m close beyond 09:15–10:00 ORB, right side of VWAP, ≥75% of the day's 1m closes on that side of VWAP (trend day), strong bar close, not stuck at PDH/PDL. ATM (OTM fallback for the ₹15k cash bucket), ₹600 risk, no fixed target: C2C at +1R, lock +1.5R at +2R, trail 0.75R. First loss = options done for the day. |
| **NIFTY Weekly Credit Spread** | Wed 14:30 entry, held to Tuesday expiry | NIFTY vs 20-day average → bull-put / bear-call, short at 0.8× expected move, 200-pt wing bought first. Stop 0.7× credit (≤3.5% of capital), profit ladder (+30%/+45%/+60%), target 85%, expiry-day exit 15:10. Restart-safe, own risk budget. **PAPER only** until a LIVE pilot (`SELL_WEEKLY_ALLOW_LIVE`). |
| **Stock Intraday (MIS)** | scan 09:31, entries till 11:00 | F&O universe → top gainers / losers → turnover + RVOL → 5 LONG + 5 SHORT. 5m close beyond 15m ORB + VWAP + PDH/PDL room + volume + trend-day filter. SL 0.3–1%, ₹300 risk, 50% at 1R (C2C), runner trailed with VWAP. Circuit / news movers skipped. |

Backtest evidence and limits: [docs/STRATEGY_REPORT.md](docs/STRATEGY_REPORT.md) · Safety audit, open risks and roadmap: [docs/AUDIT.md](docs/AUDIT.md).

Only one NIFTY options position at a time (buy OR sell). A shared ledger enforces a bot-wide ₹700/day (realized + open risk) and ₹5,000/month cap. LIVE orders count only after Angel One confirms `complete`; LIVE is blocked while the feed is simulated.

**Pre-market forecast ("Aaj ka Plan")** — the bot prepares it at 08:50 (re-login + fresh data) and updates it at 09:10
(gap + option-chain OI): NIFTY levels (PDH/PDL, CPR, pivots), VIX expected move, buying-readiness score (evidence-based),
call/put walls, ATM lot cost, per-engine plan, stock watchlist, risk budget, checklist. Run it any time (e.g. the night before):
`python -m strategy.forecast` → saved in `data/forecasts/`.

**Dashboard** (`ui/index.html`, http://127.0.0.1:5000): Aaj ka Plan · Options (chart, engine reasoning, position, OI flow) ·
Stocks · Risk & Journal · Controls. Only one bot instance can run at a time (port lock).

Offline tests: `python tests/test_strategies.py` · `python tests/test_live_chaos.py` (fake broker) · `python tests/test_weekly_spread.py`
Replay paper test on the last N real days (needs Angel login, places no orders): `python replay_paper.py --days 5`

---

## 🚀 Quick Start Guide

### 1. Clone & Setup
```bash
git clone https://github.com/ShubhamDasaya/SD_ALGO_2.git
cd SD_ALGO_2
```

### 2. Install Dependencies
```bash
pip install -r requirements.txt
```
*(Or install core libraries: `pip install smartapi-python pyotp pandas yfinance requests`)*

### 3. Configure Credentials
Copy `config.env.example` to `config.env` and enter your Angel One SmartAPI credentials:
```bash
cp config.env.example config.env
```

### 4. Run Bot & Launch Dashboard
```bash
python main.py
```
Open your browser at: **http://127.0.0.1:5000/**

---

## ⚖️ Disclaimer
*This repository is intended for quantitative research, backtesting, and educational purposes. Trading financial derivatives involves substantial risk of loss. Always test thoroughly in Paper Trading mode before deploying real capital.*

