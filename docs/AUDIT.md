# SD_ALGO_2 — Poora Audit: hum kahan sahi hain, kahan maar kha sakte hain (28 Nov 2026)

> Is file ka maqsad: koi bhi cheez "upar se achhi" na dikhe aur baad mein account na kha jaaye.
> Har point ke saath **data / code ka saboot** hai. Numbers charges ke baad ke hain.

---

## 1. Seedha jawab: kya hum sahi raaste par hain?

| Sawaal | Jawab |
|---|---|
| Option buying strategy ka edge hai? | **Shayad haan, abhi saabit nahi.** 3 mahine, 24 trades: +₹9,721, PF 2.19. t-stat 1.48 (saabit karne ko ~2 chahiye), bootstrap mein 6% chance ki edge zero ho. |
| Kamai kahan se aati hai? | **2-3 bade trend dino se.** Top 3 trades hata do to +₹9,721 → +₹829. Matlab: ek bada din miss hua (bot band, internet gaya, galti se pause) to mahina khaali. |
| Quick-momentum scalping karein? | **Nahi.** 3 mahine: −₹11,035 (89 trades, 29% win). Charges ₹11,275 = poori gross kamai. |
| OI build-up se 15 min ki direction milti hai? | **Nahi.** Long build-up / short covering / unwinding sab 45-53% — sikka uchhalne jaisa. |
| FII data se aaj ki direction? | **Nahi.** 65 din mein 52% sahi. Sirf context. |
| Intraday option selling (theta "dost")? | **Is size par nahi.** 0/96 variants har period mein positive. Gross positive tha, charges + slippage (~₹240/spread) ne kha liya. |
| Stock intraday (aapki strategy)? | **Lagbhag breakeven** (1 mahina +₹556, filters ke saath). Paper mein rakho. |

**Nateeja:** direction galat nahi hai — "kam trade, sirf trend din, loss chhota, winner ko chalne do" sahi soch hai.
Galat raasta hota: scalping, OI-blog wali direction, roz selling. Data ne teeno ko pehle hi pakad liya.

---

## 2. Account wipe-out ke raaste — kya theek hua, kya abhi khula hai

### ✅ Theek ho chuke (code + test ke saath)
| # | Khatra | Kya hota | Ab kya hai | Test |
|---|---|---|---|---|
| 1 | Do bot ek saath | Windows pe port share → har order **double** | Port lock: doosra bot start hi nahi hota | `_ExclusiveServer` check |
| 2 | Spread entry fail ke baad unwind fail | **Naked short** reh jaata | Unwind fail = poora bot HALT + critical alert | code path |
| 3 | Order timeout | Broker pe late fill, bot ko pata nahi | Cancel + final status; partial/unknown = HALT | — |
| 4 | Quote glitch | Simulator ke nakli price pe SL exit | Last **real** price rakhta hai | `test_missing_live_quote...` |
| 5 | Restart ke baad | "Pehla loss = band" bypass | Journal se aaj ka count/loss-streak wapas | `test_restart_keeps_first_loss_rule` |
| 6 | Open positions ka risk | Options ₹670 + 3 stocks → ₹1,500+ ek saath | **Open-risk room**: realized loss + khule SL-risk ≤ ₹700 | `test_open_risk_room...` |
| 7 | PAPER → LIVE switch | Paper ke loss live limit kha lete / live ke loss gine hi nahi jaate | Ledger mode ke hisaab se alag; position khuli ho to switch mana | `test_paper_losses...` |
| 8 | Minute ke andar tez gira | 1-min close tak intezaar | **Disaster stop** har 2 s, 1.6R pe | `test_fast_disaster_stop` |
| 9 | Broker aur bot alag | Bot sochta flat, broker pe position | **LIVE reconciliation** har 60 s, 2 baar mismatch = HALT + laal banner | `test_reconciliation...` |
| 10 | Start pe purani position | Pichhle crash ki position anjaan | LIVE startup pe broker positions check | — |
| 11 | PC timezone IST nahi | Saari timings galat | Startup check → PAPER force + alert | — |
| 12 | Login fail → random feed | Nakli data pe trade | Simulated feed pe **har** trade block | `test_live_blocked...` |
| 13 | Raat bhar chala | Flat candles se VWAP/high-low kharab | 09:15-15:30 ke bahar candle ignore | `test_after_hours...` |
| 14 | Session expire | Feed band, bot andha | 08:50 daily re-login + 30 s stall pe re-login | — |
| 15 | Token leak | SmartAPI library Bearer token + API key console aur `logs/` me likhti thi | Library logging band | — |
| 16 | Dashboard se galti se LIVE | Ek click = asli paisa | "LIVE" type karna padta hai | `test_dashboard_live_switch...` |

### ⚠️ Abhi khule — LIVE se pehle zaroor
| # | Khatra | Kyun khatarnak | Kya karna hai |
|---|---|---|---|
| A | **Broker pe SL order nahi** | Bot/PC/internet band = position bina stop ke (buying me max loss = poora premium ₹9-14k) | Entry ke baad SL-M order broker pe. **Dhyan:** exit se pehle SL cancel confirm karna zaroori, warna bot ka exit + SL dono chal ke **naked short** ban sakta hai. Ise LIVE-pilot me 1 lot pe test karna hai. |
| B | MARKET orders | Patle strike / tez market me bada slippage | Marketable LIMIT (LTP ± 1-2%, tick 0.05) |
| C | Ek trade ka loss ₹700 se upar ja sakta hai | Replay: 25 Nov ek trade −₹1,182 (premium 3 min me SL se kaafi neeche). Disaster stop ab ~1.6R pe rokega (≈ −₹1,000) | Agar ₹700 sakht hai to `BUY_RISK_PER_TRADE_INR` 600 → 450 aur `BUY_DISASTER_STOP_R` 1.6 → 1.3 |
| D | Ghar ka laptop | Sleep / bijli / WiFi = bot band, aur **trend din miss** (kamai unhi dino pe tiki hai) | Mumbai VPS + static IP (SEBI retail-algo rules me broker static IP maang raha hai) |
| E | Live order code kabhi asli broker pe nahi chala | Angel ke response format / reject codes me surprise | LIVE pilot: 1 lot, sirf options engine, 1-2 hafte, har order khud dekhna |
| F | Holiday list nahi | Holiday pe bot sirf feed-time se samajhta hai | NSE holiday calendar file |
| G | Purani `logs/` files me token | 10 aur 28 Nov ke `app.log` me JWT (roz expire hota hai) | `logs/` folder delete kar sakte ho |

---

## 3. Option buying: momentum, OI, theta — data kya kehta hai

### 3.1 Quick momentum kab aata hai?
1-month test (NIFTY futures 1-min volume):

| Trigger | Events | Agle 5 min | Agle 15 min |
|---|---|---|---|
| Koi bhi 1-min candle (baseline) | 5,545 | 48% usi direction | 50% |
| **Volume 3x + range 2x** | 31 | **55%**, +3.8 pts | **58%**, +2.7 pts |

Volume spike ke baad thoda momentum hai — lekin **+3 pts NIFTY ≈ +1.5 pts premium**, aur ek round trip ka kharcha ≈ ₹130 ≈ **2 pts premium**. Isliye scalp me kamai charges me chali jaati hai (3 mahine: −₹11,035).

### 3.2 OI change se direction?
Futures OI (5-min) + price, agle 15 min:

| Label | n | Usi direction me chala |
|---|---|---|
| Long build-up | 84 | 46% |
| Short build-up | 66 | 47% |
| Short covering | 60 | 45% |
| Long unwinding | 73 | 53% |

**Koi edge nahi.** Option-chain (strike-wise) OI ka history broker deta hi nahi — isliye bot ab **har 5 min apna OI record** `data/oi_history/` me save karta hai. 2-3 mahine baad isi data pe OI strategy test hogi. Tab tak OI = dashboard context, filter OFF.

### 3.3 Theta — buyer ka dushman, par intraday me sabse bada nahi
ATM NIFTY weekly, VIX 16, NIFTY flat rahe to 15 min me premium kitna girta hai (model):

| Expiry me din | ATM premium | 15 min ka theta | ₹/lot | 15 min me breakeven NIFTY move |
|---|---|---|---|---|
| 5 | ₹244 | 0.8 pt | ₹53 | 1.6 pts |
| 3 | ₹193 | 1.0 pt | ₹63 | 1.9 pts |
| 1 | ₹128 | 1.4 pt | ₹89 | 2.8 pts |
| 0 (expiry) | ₹80 | 2.1 pt | ₹136 | 4.2 pts |

**Seekh:** 15-30 min ke trade me theta se zyada **charges + slippage (~₹130/trade)** maarte hain. Theta tab maarta hai jab trade ghanton chale bina move ke, ya expiry day ho. Isliye:
* entry sirf trend-day filter ke saath (move aane ki sambhavna zyada),
* galat hue to SL turant (1R),
* sahi hue to trail — fixed target nahi (kamai bade dino se aati hai).

### 3.4 Theta "dost" (selling) — kyun abhi kaam nahi kiya
Intraday spread me poore din ka theta nahi milta (overnight theta sabse bada hota hai), aur 4 orders ka kharcha ~₹240. Selling tab kaam kar sakti hai jab: positional weekly spread (overnight hold, margin chahiye), ya expiry-day — dono abhi research me hain (`SELL_MODE="EXPIRY_SPREAD"` paper me).

---

## 4. Galat trend (jaal) jinse bachna hai
1. **Scalping 1 lot pe** — charges jeet jaate hain (saboot: §3.1).
2. **OI blogs ki direction** — data me 45-53% (§3.2).
3. **"Narrow CPR = trend day"** — 65 din me koi fark nahi.
4. **Har din trade** — kamai 2-3 trend dino se; range din pe bahar rehna hi profit hai.
5. **Backtest ka best variant uthana** — 1 mahine ka winner (FII filter) 3 mahine me fail hua. Hamesha teen hisson me check.
6. **Loss ke baad limit badhana / kill-switch reset** — dashboard pe reset button hai; use sirf galti (bug) ke baad karo, loss ke baad nahi.
7. **Bina paper ke LIVE** — ab tak ek bhi asli order is code se nahi gaya.

---

## 5. Add-ons — kya jodna chahiye (priority order)

**P0 — LIVE se pehle (zaroori)**
1. Broker-side SL-M order + double-exit protection (khatra A)
2. Marketable LIMIT orders (B)
3. Mumbai VPS + static IP + auto-start (D)
4. Telegram/WhatsApp alert: entry, exit, HALT, mismatch, feed stall
5. LIVE pilot: 1 lot, options only, 2 hafte (E)
6. NSE holiday calendar (F)

**P1 — accuracy / speed**
7. Angel WebSocket feed (1 s polling ki jagah tick) — exits tez
8. Weekly auto-report: paper trades vs backtest expectation (drift pakadne ke liye)
9. OI history (shuru ho gaya) → 2-3 mahine baad OI filter ka backtest
10. Real option candles ka daily record (model error 7-12% hatane ke liye)

**P2 — naye edge (research, paper)**
11. SENSEX weekly (BSE, lot 25) — wahi trend-day logic, doosra instrument = zyada mauke
12. Positional weekly credit spread (theta ka asli fayda) — overnight margin chahiye
13. Event filter (RBI policy, budget, US CPI din) — trend/volatility zyada hoti hai

---

## 6. Code map (naye developer ke liye)
```
main.py                 orchestrator: feed -> engines; daily jobs (08:50 prep, 09:10 forecast, 09:20 holiday);
                        safety loop (2 s disaster stop, 60 s reconciliation); alerts
config.py               har number yahin (sections: broker, charges, capital, risk, session, 3 engines)
angel_connector.py      Angel One: login/relogin, quotes, candles, orders (+fill confirm, cancel on timeout)
instruments.py          scrip master: NIFTY options/futures, expiry, lot size, F&O stock universe
data_stream.py          1 s NIFTY LTP -> 1-min candles; holiday wait; stall re-login
strategy/index_engine.py    NIFTY buy (VWAP trend-day ORB) + expiry spread signals
strategy/stock_intraday.py  stock entry/exit rules (pure functions)
strategy/oi_flow.py         option-chain OI flow + FII + OI history recorder
strategy/forecast.py        "Aaj ka Plan" (python -m strategy.forecast)
execution/order_manager.py  options orders, exits (C2C / ratchet / disaster), charges
execution/stock_engine.py   scanner + stock execution
execution/capital.py        equity -> risk, caps, buckets, lots (dynamic)
execution/risk_ledger.py    day/month limits, OPEN-risk room, charge budget, journal (restart-safe)
dashboard.py + ui/index.html   local dashboard (http://127.0.0.1:5000)
backtest/                lab (variants), pricing model, data loader
replay_paper.py          live code pe purane din chalana (no orders)
tests/test_strategies.py 20 tests · tests/test_live_chaos.py 18 LIVE chaos tests (fake broker)
docs/STRATEGY_REPORT.md  strategy evidence · docs/AUDIT.md  yeh file
```
Rules jo code me follow hote hain: har tunable number `config.py` me; har broker call `angel_connector.py` se;
risk ka har faisla `risk_ledger.py` se; koi bhi naya safety rule = naya test.

---

## 7. LIVE se pehle checklist
- [ ] 1 mahina paper: ≥ 15 option trades, P&L backtest ke range me (−₹3k se +₹6k/mahina normal maano)
- [ ] P0 add-ons 1-6 ho gaye
- [ ] Account me ₹15k cash, pledge margin dikh raha
- [ ] PC/VPS timezone = India Standard Time
- [ ] Pehle hafte: sirf options, 1 lot, har order Angel app me khud milao
- [ ] Monthly cap ₹5,000 hit = 1 mahina ruk ke review — limit badhaana nahi

---

## 8. Profit target ₹10-12k/mahina — imaandaar hisaab (29 Nov update)

**Buying akele se (Monte Carlo, 3-mahine ke 24 trades ko resample karke, ~7.8 trades/mahina):**

| Lots | Risk/trade | Median mahina | ₹10k+ mahina | 12-mahine worst-5% drawdown | Kitna CASH chahiye |
|---|---|---|---|---|---|
| 1 (abhi) | ₹600 | ₹2.8k | 5% | −₹6.4k | ₹15k |
| 2 | ₹1,200 | ₹5.5k | 29% | −₹13k | ₹30k |
| 4 | ₹2,400 | ₹11k | 52% | −₹25k (aadha capital) | ₹55k |

* Yeh tab hai jab backtest ka edge future me bhi utna hi rahe — **guarantee nahi**.
* **Naya red flag:** trend-filter ek nukeeli choti pe hai — 70%: +₹2.8k, **75%: +₹9.7k**, 80%: +₹0.8k (3 mahine).
  Parameter thoda hile aur result gir jaaye = edge kamzor ho sakta hai. Paper trading me yahi sabse pehle dekhna.
* Buying me baaki levers (ITM strike, ORB 30/60, entry time, 2nd trade) teeno periods me consistently behtar nahi nikle → koi change nahi.

**Pledge margin ka asli use — positional weekly credit spread (`backtest/positional_lab.py`):**
Wednesday 14:30 entry, NIFTY 20-din average ke upar → bull-put, neeche → bear-call; short = 0.8 × expected move,
200-pt wing, 70% credit pe target, 1× credit pe stop, warna Tuesday expiry 15:15 pe exit.

| | Trades | Net | Win | Worst trade | Teeno periods |
|---|---|---|---|---|---|
| TREND spread (best, robust family: 36/216 settings har period me +) | 13 | **+₹9,888** | 92% | −₹2,241 | +4.4k / +1.6k / +3.9k |
| Same, 100-pt wing (kam max loss) | 13 | +₹4,502 | 92% | −₹1,229 | sab + |

Khatre: theoretical max loss ek trade pe ₹5.7k (100 wing) / ₹11.7k (200 wing) gap ke din; position raat bhar khuli
(CARRYFORWARD product, margin ~₹25-30k); sirf 13 trades; OTM premium model ka error 15-25%.
**Yeh ₹700/din wali limit me fit nahi hota** — selling ke liye alag risk budget chahiye (aapka faisla).

**Realistic picture (agar dono edge paper me tikein):** buying ~₹3k + weekly spread ~₹1.5-3k ≈ **₹4.5-6k/mahina**
(~9-12% on ₹50k), drawdown months zaroor aayenge. ₹10-12k ke liye risk 2-4x karna padega — tab ek bura hafta
₹10-25k le sakta hai. Scalping se yeh target paana data me sabse tez account khaali karne wala raasta nikla.

## 9. Dynamic capital (execution/capital.py)
Equity = cash + pledge margin (LIVE: Angel funds, PAPER: config). Risk 1.2%, day 1.4%, month 10% of equity — har ek
aapki absolute limit (₹600 / ₹700 / ₹5,000) se capped. Loss hone pe limits khud chhoti, capital badhne pe sirf aapki
ABS limit tak badi. Broker se galat/zero data = risk kabhi nahi badhta; equity < ₹20k = trading band.
Option-buy lots risk budget se (abhi 1 lot; `MAX_LOTS_CAP` = 3).

## 10. LIVE ko simulator me pakadna (tests/fake_broker.py + tests/test_live_chaos.py — 18 tests)
Asli `angel_connector` → order manager → reconciliation code ek jaan-boojh ke galti karne wale nakli Angel pe chalta hai:
reject, slow fill, cancel ke dauraan fill, partial fill, order gum, network error, exit reject, quote outage,
spread leg fail + unwind fail, stock partial/exit fail, anjaan broker position, capital data kharab, aur
**5 asli trading din LIVE mode me (live == paper trades, har din broker flat, 0 mismatch)**.
Is simulator ne 2 naye asli bug pakde, dono fix:
* order bhejte waqt network error → pehle "fail" maana jaata tha (order exchange tak pahunch sakta tha) → ab UNKNOWN = poora bot HALT
* timeout ke baad order book me order na mile → pehle "fail" → ab UNKNOWN = HALT
Mutation check: fix hata ke chalaya to test fail hua (tests asli me pakadte hain).

## 11. Profit ladder (break-even + trailing) — aapka plan, data ke saath
`strategy/exits.py` — ek hi niyam teeno engines ke liye. Stop sirf trade ke favour me khiskta hai.

**Option buying** (R = ₹600 risk): +0.5R → stop −0.5R · +1R → break-even (charges samet) · +2R → +1R lock ·
+4R → +3.5R lock · phir peak se 0.5R trail. Fixed target nahi.

| Exit (3 mahine) | Net | PF | Avg loss | Teeno periods |
|---|---|---|---|---|
| Purana ratchet | +₹9,721 | 2.19 | −₹680 | +330 / +2,850 / +6,542 |
| **Ladder (ab live code me)** | **+₹10,873** | **2.43** | **−₹632** | **+480 / +3,137 / +7,256** |

Live-code replay (pichhla mahina): +₹3,796 → **+₹4,999**.

**Weekly spread (200 wing)**: +30% credit → stop −50% · +45% → break-even · +60% → +30% lock · target 85% · shuruaati stop 0.7× credit
→ +₹9,888 se **+₹12,399**, worst trade −₹2,241 se **−₹1,855**.

**Stocks** (1 mahina live-code replay, ₹700 bot cap ke saath): 50% at 1R + VWAP trail **−₹877** → ladder **+₹1,347**
(dono halves +: +₹706 / +₹641). Stocks ka default ab LADDER.

**Yaad rakhna:** ladder sirf un trades ko bachati hai jo pehle profit me jaate hain. Jo trade shuru se ulta jaaye
(3 mahine ke saare bade loss aise hi the) use sirf shuruaati SL rokta hai.

## 12. Indicator filters — 12 test kiye, ek bhi nahi apnaya (`backtest/filter_lab.py`)
Niyam: filter tabhi jab **teeno time-periods me alag-alag** P&L badhaye aur ≥60% trades rakhe.

* **Buying:** ADX, RSI, Supertrend, EMA20 slope, Bollinger squeeze, ATR expansion, daily trend, gap, VIX, volume,
  time, expiry — sab ne munafa **ghataya** (VWAP trend-day filter pehle hi wohi kaam karta hai).
  Trend-day filter hata ke koi bhi indicator usko replace nahi kar paaya (−₹5,604 → max −₹2,755).
* **Green dot:** breakout candle pe volume ≥1.5x → 3/3 winners (44% winners me, 3% losers me) — sample chhota,
  isliye filter nahi; har trade ke saath `fut vol ratio` journal me save hota hai, paper data se faisla.
* **Weekly selling:** VIX level/trend, trend strength, daily RSI, quiet week, DTE — sab ne ghataya.
  Entry ka **din** asli fark: Wednesday +₹12.4k (93%), Mon +₹3.0k, Thu +₹3.1k, Fri +₹4.8k. Saare loss October ki
  girawat me aaye. Margin ke hisaab se ek waqt me **ek spread** → Wednesday.
* **Futures chart:** VWAP pehle se futures ke volume se banta hai. Poora signal futures pe chalane ka fair test
  sambhav nahi (1 mahine ka data, zyada tar next-month contract).

## 13. Engine 2 — Weekly trend credit spread (paper me chalu, LIVE band)
`execution/weekly_spread.py` · tests: `tests/test_weekly_spread.py` (7)

* Wednesday 14:30-15:00: NIFTY 20-din average ke upar → bull put, neeche → bear call; short = 0.8 × expected move,
  200-pt wing **pehle** kharida jaata hai. Ek waqt me ek hi spread.
* Exit: stop 0.7× credit (max = capital ka 3.5%, ₹2,300 se upar kabhi nahi) · ladder +30% → −50%, +45% → break-even,
  +60% → +30% lock · target 85% · expiry din 15:10 pe band (exercise ka risk nahi).
* Apna risk budget ("SELLING"): khula spread buying/stocks ki ₹700 din wali room nahi khaata, lekin realized loss
  din aur mahine dono me ginta hai.
* Position `data/positions/weekly_spread.json` me (atomic write) → restart/raat ke baad wapas aati hai.
* LIVE: `SELL_WEEKLY_ALLOW_LIVE = False` (pilot ke baad hi on karna). On ho to CARRYFORWARD product, wing first,
  fail leg unwind (short pehle), unwind fail / unknown fill = poora bot HALT; reconciliation CARRYFORWARD legs ginta hai.

**Live engine ka 3-mahine replay (model prices):** 14 trades, **+₹12,714**, 13 jeete, worst −₹1,401 (lab +₹12,893 — port sahi).
Do galtiyan pakdi gayin: (1) lab har 5 min check karta tha → 09:15 gap spikes miss → ab har minute; (2) replay harness
VIX missing hone pe 15 maan leta tha → nakli stop; ab last known VIX. Sample sirf 14 trades — paper me parkhna hai.

## 14. 2-saal LIVE simulation (`python -m backtest.live_sim`) — sabse zaroori nateeja
Asli code (engine, order manager, weekly spread, stocks, ledger, capital, reconciliation) LIVE mode me, nakli Angel
broker (quotes, fills, positions, 1% chaos: reject / slow fill / quote outage), virtual clock, **har subah restart**,
499 sessions (25-Nov-2024 → 27-Nov-2026), har minute invariant checks.

**Safety: 2 saal me ek bhi naked short, broker-bot mismatch, ulta khiska stop ya 14:45 ke baad khuli intraday
position nahi.** Code ka safety dhaancha mazboot hai.

**Pakde gaye bugs / khatre (sab fix ya lock):**
| # | Kya mila | Fix |
|---|---|---|
| 1 | Stocks subah risk-room bhar dete the → options (zyada mazboot) ke 8 me se 6 trade block | Stocks ab options ke liye 1 trade ka risk reserve chhodte hain |
| 2 | Weekly spread "Wednesday" fixed tha — Aug-2025 tak expiry Thursday thi → 1-din wala alag trade | Entry ab "expiry se 6 din pehle" (`SELL_WEEKLY_ENTRY_DTE`) |
| 3 | Lagatar loss cash khatam kar dete hain (pledge loss nahi bharta) → buying apne aap band | Asli duniya ka khatra — cash top-up / drawdown pe ruk ke review |
| 4 | Overnight gap stop ko langh jaata hai: ek weekly trade −₹5,430 (stop ₹2,275) | Tail risk, wing chhota karna hi ilaaj; isliye selling LIVE band |
| 5 | Simulator/lab me: 5-min check, VIX default, Thursday expiry | Sab theek |

**Strategy (fixed ₹15k cash, charges ke baad):**
| | 2 saal | Quarters + |
|---|---|---|
| Option buying (chuni hui) | **−₹36,170** (lab) / −₹20,733 (live sim, 214 trades, 21% win) | 2/9 |
| Option buying — 72 variants | **71 negative**, median −₹39,569 | — |
| Weekly TREND spread (chuna hua) | **−₹4,938** (100 trades) | 4/9 |
| Weekly selling, aaj ke calendar wale 72 variants | 5 positive; best: condor 1.0×EM, 200 wing, SL 0.7× → +₹6,925, worst trade −₹5,035 | 6/9 |

Pichhle 3 mahine (Aug-Nov 2026) ke achhe numbers **overfitting** the — usi period pe parameters chune gaye the.

**Faisla:** `LIVE_TRADING_ENABLED = False` (hard lock). Bot paper me chalta rahega taaki **asli** premiums / OI
data jama ho (model ka error 7-25% hai). Naya strategy research walk-forward tarike se hoga: ek period pe chuno,
agle anjaan period pe parkho; sirf wahi LIVE jaaye jo dono me tike.

## 15. Chart pe aankh se jaanch + walk-forward (`backtest/charts.py`, docs/charts/*.png)
**Chart se pakde gaye data bugs (fix):** (1) VIX 980 minute missing → backtest 15 maan leta tha → nakli SL
(1-Sep-2025: −₹1,619 asal me +₹620) → ab last VIX; (2) BEES-VWAP har minute ke ratio se aari jaisa → running-mean ratio;
(3) LIVE VWAP me futures basis har minute → ab smooth average.

**Loss kahan se (249 trades, 2 saal):** false breakout (15 min me wapas ORB ke andar) 103 trades **−₹66k**;
breakout jo tika **+₹26k**; expiry din −₹23k; 10-11 baje ki entry −₹34k.

**Walk-forward (216 variants: 1/3/5 min, 0-2 confirmation candles, candle-low vs structure SL, VWAP filter,
start 10:00/10:30, ladder/2R; expiry din skip):** Saal-1 me **0** variant positive; Saal-1 ke top-10 ka Saal-2 average
**−₹19,829**; dono saal positive: **0**. Timeframe ka fark nahi (1m −₹38k, 3m −₹40k, 5m −₹41k avg).
False breakout ko "wait karke" pakadna kaam nahi karta — kaunsa breakout tikega yeh sirf baad me pata chalta hai.
**Nateeja:** NIFTY ORB-breakout option buying me (is data, is cost pe) edge nahi hai. Settings badalne se nahi banega.

## 16. Breakout vs false breakout — event study + fade (500 first breakouts, 2 saal)
* 76% breakouts 30 min me wapas ORB ke andar (median 2 min). Volume, VWAP doori/slope, gap, ORB size, time —
  false aur held me fark lagbhag zero. Sirf: PDH/PDL ke paas breakout 87% false, PDH/PDL ke paar 69%.
* False breakout ko ulta trade (fade, 48 variants): Saal-2 me **0** positive; Saal-1 best (+₹2.8k, 14 trades) → Saal-2 −₹4.9k.
* Nateeja: ORB edge ke aas-paas NIFTY ka 1-min move zyada tar noise hai — dono taraf (breakout aur fade) charges +
  premium decay ke baad ghata. ORB family band.

## 17. VWAP setups (`backtest/vwap_lab.py`) — reclaim/trap, loss, pullback, mean-reversion
Targets: 15-min high/low, PDH/PDL, day high/low, VWAP. 48 variants, Saal-1 pe chuna, Saal-2 pe parkha:
Saal-1 positive **0**, dono saal positive **0**. Average Saal-1: reclaim/loss −₹41k, pullback −₹26k, mean-rev −₹7k.
Chart check (07-Jan-2025): setup code sahi trigger karta hai; loss flat-VWAP chop din + ek candle me 100-pt
reversal (premium stop ke paar) se. Total ~300+ intraday NIFTY option-buying variants (ORB, fade, VWAP) — koi edge nahi.
