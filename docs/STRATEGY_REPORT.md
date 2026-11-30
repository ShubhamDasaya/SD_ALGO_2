# SD_ALGO_2 — Strategy research & backtest report (Nov 2026)

> ⚠️ **UPDATE (2-year live simulation, see docs/AUDIT.md §14):** the 3-month results below did NOT hold over
> Nov-2024 → Nov-2026. The chosen option-buying strategy lost ₹36k and 71 of 72 buying variants were negative;
> the weekly TREND spread lost ₹4.9k. The numbers below were overfitted to Aug-Nov 2026. LIVE trading is locked.

Capital: ~₹52k (pledged holdings + cash). Risk rules: options max ₹700/day, bot max ₹700/day (realized + open risk; was ₹1,000 during the backtests),
₹5,000/month, broker-charge budget ₹200/day. All results below are **after charges**
(₹20/order, STT 0.15% on option sell side (Budget 2026), exchange/SEBI/GST/stamp, plus 1 pt
slippage per option leg).

## 1. Research summary (web)
| Finding | Effect on design |
|---|---|
| Mechanical intraday NIFTY iron condor / iron fly lost money over May–Nov 2026 (TradesViz, costs included). | Selling is **not** run every day; tested only with range filters. |
| OI must be read together with price/premium; OI alone can't tell who is writing. | OI flow = call/put writing vs unwinding (OI change + premium change), used as context. |
| FII participant-wise OI is a daily/positional indicator, not intraday. | FII used as a daily bias filter candidate. |
| SEBI: only one weekly index per exchange (NIFTY on NSE, SENSEX on BSE); Bank Nifty is monthly-only. | NIFTY weekly options are the main instrument. |
| STT on option sell premium raised to 0.15% from 1-Apr-2026. | Charges updated in `config.py`. |

## 2. Method
* Data (real): NIFTY / India VIX / NIFTYBEES 1-min (Aug 24 – Nov 27 2026, 65 sessions), NIFTY futures
  1-min + futures OI, NSE participant OI (FII/DII/Pro/Client) for every day.
* Option premiums: Black-Scholes with IV = VIX × calibrated factor. Calibrated against real option
  candles of the last 6 sessions: mean error 4–8% ITM/ATM, ~10–12% at 0.5–1% OTM.
* Robustness rule: a variant is only trusted if it is positive in **each third** of the 3 months,
  and its parameter neighbours are also positive (no single lucky peak).
* Tools: `backtest/option_lab.py` (grid lab), `replay_paper.py` (runs the **live bot code**).

## 3. Option buying — chosen: "VWAP Trend-Day ORB Breakout"
Rules (no lagging indicators):
1. Opening range 09:15–10:00. Skip the day if range > max(160, 0.65 × VIX-implied day move).
2. Entry 10:00–13:30 on a closed 5-min bar: close beyond ORB high (CE) / low (PE), on the same side
   of VWAP, close in the top 35% (CE) / bottom 35% (PE) of the bar, not more than max(30, ½ range) past
   the edge, not within 20 pts under PDH (CE) / above PDL (PE).
3. **Trend-day filter:** ≥ 75% of the day's 1-min closes on the trade side of VWAP (institutions
   holding price on one side of their benchmark).
4. Strike: ATM, 1–2 strikes OTM if 1 lot does not fit the ₹15k cash bucket.
5. Exit — **no fixed target**: premium SL = min(₹600 / qty, ½ × spot distance to invalidation + 2);
   spot invalidation below max(ORB edge, VWAP) − 10; **C2C** (cost + charges) at +1R;
   at +2R lock +1.5R, then trail peak − 0.75R; square-off 14:45.
6. One trade per direction per day; first losing options trade ends options for the day.

| Variant (3 months, 65 days) | Trades | Net ₹ | Win % | PF | Max DD ₹ | Thirds ₹ |
|---|---|---|---|---|---|---|
| Baseline (old rules style: breakout, fixed 2R, no trend filter) | 40 | −951 | 32 | 0.95 | −8,034 | 1026 / 804 / −2782 |
| FII filter + premium trail (best in 1-month test) | 24 | +396 | 29 | 1.04 | −4,135 | −2051 / 2124 / 324 |
| **Chosen: trend-day 75% + ratchet, ₹600 risk** | **24** | **+9,721** | **50** | **2.19** | **−2,559** | **330 / 2850 / 6542** |

* 29 of 129 neighbouring parameter sets were positive in all three thirds (robust family).
* Slippage 0.5 pt instead of 1 pt: +₹10,501. Exit reasons: 14 trailed/C2C, 10 stop-loss.
* Live-code replay of the last month (same pricing) reproduced the lab trades: +₹3,796.
* FII bias and futures-OI build-up filters did **not** help over 3 months → shown on the dashboard
  and written to the journal, not used as gates.

## 4. Option selling (hedged)
| Variant | Result |
|---|---|
| Range-day iron condor (ORB inside) | 0 signals in a high-range month; 5 trades in "afternoon" form, all losers (−₹2,486) |
| 2-leg credit spread beyond day extreme, 96 variants | 0/96 positive in all thirds; median −₹6,649 / 3 months. Gross was positive but charges+slippage (~₹240/trade) ate it |
| Expiry-day credit spread (best of 24) | +₹471 over 9 trades — breakeven, not trusted |

**Decision:** `SELL_MODE = "OFF"`. `SELL_MODE = "EXPIRY_SPREAD"` is available for paper research.
A positional (overnight) weekly spread is the next thing worth testing — it needs margin overnight and
is outside the current 10:00–14:45 office schedule.

## 5. Stock intraday (user strategy: gainers/losers → volume → 15m ORB + PDH/PDL + VWAP + volume)
1-month replay of the live engine on 1-min data of 218 F&O stocks:

| Variant | Net ₹ (21 days) | H1 / H2 |
|---|---|---|
| Fixed 2R target | −791 | |
| Trailing, no target | −1,166 | |
| + entries only till 11:00 | +203 | 678 / −472 |
| + VWAP trend-day 75% | −528 | 436 / −962 |
| **+ both (chosen)** | **+556** | **1093 / −534** |

Roughly breakeven → **keep the stock engine in paper** until a month of paper results shows an edge.
Stocks leave ₹70 of the daily charge budget for one option trade.

## 6. Final combined replay (live bot code, last 21 sessions, one shared ₹200/day charge budget)
| Engine | Net ₹ after charges |
|---|---|
| NIFTY option buying | +4,978 (7 trades: 4 trailed winners, 3 stop-losses) |
| Stock intraday | +295 |
| **Bot total** | **+5,272** |

## 7. Limits of this evidence
* 24 option trades in 3 months is a small sample; a good result can still be luck.
* The 3 months contained a fall (24,300 → 22,400) and a strong rally (→ 26,000): trend-friendly.
  A long sideways month would hurt the buying strategy (it would mostly stay out, by design).
* Premiums are modelled (7–12% error), not historical quotes.
* Not investment advice. Paper-trade at least 1 month before going live.

## 8. Next steps
1. Paper-trade from Monday; review `trade_journal.csv` weekly (OI/FII context is logged per trade).
2. After 20+ paper trades: decide on `OI_FILTER_MODE = "CONFIRM"` using the logged OI context.
3. Research positional weekly credit spreads; SENSEX (BSE, Thursday expiry, lot 25) as a 2nd index.
