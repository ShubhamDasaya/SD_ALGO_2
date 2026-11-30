# Stock Intraday (MIS) — Trade Lifecycle & Upgrade Readiness Audit (29 Nov 2026)

Scope: sirf Stock MIS engine. Options Buy aur Weekly Spread OFF maane gaye hain; koi overnight position nahi.
"LIVE" = `strategy/stock_intraday.py` + `execution/stock_engine.py`. "R4" = `backtest/stock_lab.py` (sirf backtest).
Har jagah jahan dono alag hain wahan **[FARK]** likha hai. `LIVE_TRADING_ENABLED = False` (config.py:60) — is audit me koi badlav nahi.

---

## Section 1 — Ek din ka step-by-step walkthrough (08:50 → 15:00)

### Step 1 — Startup, login, capital, holiday
**LIVE**
1. `main.py:39` — dashboard port lock (doosra bot start nahi hota).
2. `main.py:40` — Angel One login (`get_shared_connector`).
3. `main.py:79-80` — `CapitalManager.apply()`: equity = cash + pledge (LIVE: Angel `rmsLimit`, `capital.py:36-43`; PAPER: `PAPER_CASH + PAPER_PLEDGE_MARGIN` + mahine ka loss, `capital.py:44-46`).
4. `main.py:217-228` — timezone IST nahi → PAPER force; LIVE mode bina hard lock → PAPER; LIVE me broker positions reconcile.
5. `main.py:323-325` — 08:50–09:15: `_premarket_prep` (`main.py:285-299`): re-login, instruments reload, capital dobara apply.
6. `main.py:329-331` — 09:20–10:00: holiday check `_check_market_open` (`main.py:301-311`): NIFTY quote ke `exchFeedTime` me aaj ki date hai ya nahi → `stream.is_market_closed`.
7. **Kamzori:** stock engine `is_market_closed` padhta hi nahi. Woh sirf weekday + time check karta hai (`stock_engine.py:327`). Holiday par 09:31 scan chalega; aaj ki 5m candles khaali aane se sab picks drop ho jaate hain (`stock_engine.py:122-124`). Yaani holiday par trade na hona ek accident hai, design nahi.

**R4:** koi login/holiday nahi — pickle se data load (`stock_lab.py:622`, NIFTY `stock_lab.py:671`). **[FARK]**

### Step 2 — Market trend (NIFTY) aur stock trend (VWAP)
**LIVE**
- **NIFTY filter: NAHI hai.** Stock engine NIFTY direction bilkul nahi dekhta. **[FARK]**
- **Stock VWAP trend** (`stock_engine.py:160-162`): har 5-sec quote par `ltp > avgPrice` (exchange VWAP) gina jaata hai.
  - Share = `vw_above / vw_total` (SHORT ke liye `1 − share`).
  - Threshold ≥ 0.75 (`config.py:206`), tabhi lagta hai jab `vw_total ≥ 6` ho (`stock_intraday.py:64-68`).
  - Ginti scan (09:31) ke baad shuru hoti hai, 09:15 se nahi.

**R4**
- **NIFTY:** har 5m bar par NIFTY % = (bar close − prev day close) / prev close × 100 (`stock_lab.py:671-686`). `_market_ok` (`stock_lab.py:151`):
  - % > +0.3 → sirf LONG
  - % < −0.3 → sirf SHORT
  - beech mein → dono side allowed
- **Stock VWAP trend:** 09:15 se 5m closes ka share VWAP ki sahi side, threshold ≥ 0.45 (`stock_lab.py:65`, logic `stock_lab.py:297`).
- **VWAP:** apna typical-price (H+L+C)/3 × volume cumulative, 5m bars se (`stock_lab.py:104`). **[FARK: live exchange `avgPrice` use karta hai]**

### Step 3 — Scan & stock selection
**LIVE** (`stock_engine.py:65-141`)
1. **Time:** 09:31 (`config.py:192`), din me ek baar (`stock_engine.py:329`).
2. **Universe:** `instruments.fno_stock_universe()` (~200 F&O stocks) → batched FULL quotes (`stock_engine.py:72-74`).
3. **Filters** (`stock_engine.py:80-88`):
   - price ₹100–5,000 (`config.py:198-199`)
   - |percentChange| ≤ 7% (`config.py:200`)
   - circuit se 2% door (`config.py:201`, `stock_engine.py:143-148`)
   - turnover = volume × avgPrice ≥ ₹20 Cr (`config.py:203`)
4. **Ranking:** percentChange (prev close vs LTP @09:31) se top 15 gainers + top 15 losers (`stock_engine.py:91-92`, `config.py:197`).
5. **RVOL** = aaj ka volume / (10-din avg daily volume × U-curve fraction) (`stock_engine.py:31-38`, `94-105`); filter ≥ 1.5 (`config.py:202`).
6. **Final:** RVOL ke hisaab se sort → top 5 har side (`stock_engine.py:111-115`, `config.py:196`).
7. **ORB:** pehle 15 min ka high/low; koi frozen bar (H = L) ho toh stock drop (`stock_engine.py:118-130`).

**R4** (`stock_lab.py:165-205`)
1. **Universe:** cache ke saare stocks; koi price/turnover/circuit filter **nahi**. **[FARK]**
2. **Gap** = pehli 5m candle ka open vs prev close; 0.3% ≤ |gap| ≤ 5% (`stock_lab.py:60`).
3. **RVOL** = pehli 4 candles ka volume / (10-din avg daily × 0.10), round 2 decimal, ≥ 1.5 (`stock_lab.py:187-190`).
4. **Ranking:** gap % se top 5 gainers + 5 losers (`stock_lab.py:196`). **[FARK: live RVOL se rank karta hai]**

### Step 4 — Entry trigger
**LIVE** (`stock_intraday.py:48-98`, bars `stock_engine.py:158-185`)
- **Bars:** 5m candles, quotes se khud banti hain (5-sec poll); bar close par evaluate hota hai.
- **Window:** bar close 09:31–11:00 (`stock_intraday.py:50`, `config.py:193`).
- **LONG conditions:**
  - close > ORB-H **aur** close > VWAP (`stock_intraday.py:70`)
  - agar close ≤ PDH ho toh PDH kam se kam 2R door hona chahiye (`stock_intraday.py:74`, `ROOM_R` `:23`)
  - bar volume ≥ 1.5 × aaj ki saari pichhli 5m candles ka average (`stock_intraday.py:52-55`, `config.py:205`)
- **Body/close strength ka koi check nahi.** **[FARK]**
- **SHORT:** mirror — ORB-L, PDL (`stock_intraday.py:84-97`).
- Circuit ke paas signal ho toh skip (`stock_engine.py:181`).
- Entry ke liye evaluate mein VWAP naye tick ka jaata hai, closed bar ka nahi (`stock_engine.py:180`).

**R4** (`stock_lab.py:242-330`)
- **Window:** bar close 09:30–11:00 (`stock_lab.py:289`).
- **NIFTY filter** pass hona chahiye.
- **VWAP touch:** LONG mein low ≤ VWAP × 1.015 (`stock_lab.py:66`, `:309`).
- **Close:** VWAP ke upar aur green candle.
- **Body** ≥ 60% of range (`stock_lab.py:67`).
- **Close position:** (close − low)/range ≥ 0.60 (`stock_lab.py:68`).
- **Volume** ≥ 1.2 × pichhli 10 candles ka avg (`stock_lab.py:69`, `:320`).
- **[FARK: R4 = VWAP retest; LIVE = ORB breakout]**

### Step 5 — Quantity & capital
**LIVE**
- **Risk/trade** = min(0.6% × equity, `ABS_MAX_RISK_PER_TRADE`/2 = ₹300) (`capital.py:65`, `config.py:87`, `:91`).
- **Stock bucket** = pledge × 0.3 (`capital.py:73`, `config.py:96`). **Sirf pledge se banta hai — cash se nahi.**
- **qty** = min(⌊risk ÷ SL distance⌋, ⌊free bucket × 5 ÷ price⌋) (`stock_intraday.py:101-104`). Free bucket = bucket − khule trades ka margin (`stock_engine.py:190-192`).
- **Gates** (`stock_engine.py:199-205`, `risk_ledger.py:155-192`):
  - open risk (risk×qty + ₹65) ≤ stock day room
  - bot day room
  - charge budget: aaj ke charges + ₹65 + ₹70 (options reserve) ≤ ₹200/din (`config.py:114`, `:218`)
  - max 3 khule trades, max 4 trades/din
- **Auto-scale:** risk sirf ₹300 tak badhta hai (0.6% × ₹50k = ₹300 par cap lag jaata hai). Bucket pledge ke saath badhta hai, lekin qty risk se capped hai. **Yaani ₹50k ke upar practically scale nahi hota.** Capital din mein sirf startup aur 08:50 par refresh hota hai.

**R4:** risk ₹300 fixed, bucket ₹15k × 5, qty par 1000 ka cap (`stock_lab.py:353-355`). Charge budget aur risk room ka model **nahi**. **[FARK]**

### Step 6 — Order execution & SL storage
**LIVE**
1. `stock_engine.py:240` → `_order` → `angel_connector.place_order`: variety NORMAL, **ordertype MARKET**, product INTRADAY (`angel_connector.py:178-183`).
2. **Fill confirm** (`angel_connector.py:196-240`): 8 sec tak order book poll.
   - complete → `avg_price`
   - rejected/cancelled → fail (entry skip, `stock_engine.py:241`)
   - timeout → cancel order, phir final state padhna; partial/unknown → **poora bot HALT** (`stock_engine.py:214-217`)
   - network error → unknown → HALT (`angel_connector.py:187-190`)
3. **PAPER:** fill = LTP, slippage zero (`stock_engine.py:243`).
4. **SL broker par NAHI jaata.** SL sirf memory dict `positions` mein rehta hai (`stock_engine.py:245-251`). Fill slippage ke hisaab se SL/target shift hote hain (`stock_engine.py:244`).
5. Open risk ledger mein register hota hai (`stock_engine.py:252`).
6. **Monitoring:** har 5 sec poll (`config.py:195`) → `manage()` → `ltp ≤ sl` check (`stock_intraday.py:124`). Exit bhi MARKET order (`stock_engine.py:259-292`). Exit fail → ek retry → engine pause (`stock_engine.py:263-268`).
7. Restart par positions memory se gayab (`stock_engine.py:53`, `:315`). LIVE mein startup reconcile HALT karta hai (`main.py:256-258`).

**R4:** entry = signal candle ka close; SL candle ke low/high se check hota hai (pehle SL, phir trail) (`stock_lab.py:374`). **[FARK: live tick-level, 5-sec delay]**

### Step 7 — Ladder trail, exit, square-off
**LIVE** — `STOCK_EXIT_MODE = "LADDER"` (`config.py:212`) → `manage_position` ladder branch (`stock_intraday.py:118-127`) hamesha return karta hai, isliye partial wala code (`stock_intraday.py:128-140`) chalta hi nahi.
→ **Partial booking NAHI hoti; sirf 2 orders (1 entry + 1 exit).** Confirmed.

Ladder (`config.py:213-214`, `exits.py:24-50`):
1. Har poll par peak = max(peak, LTP) update hota hai.
2. peak_R = (peak − entry) / risk.
3. Ladder steps:
   - peak ≥ 0.5R → SL = entry − 0.5R
   - peak ≥ 1R → SL = entry + per-share charges (break-even)
   - peak ≥ 2R → SL = entry + 1R + charges
   - peak ≥ 4R → SL = entry + 3.5R + charges
   - uske baad SL = peak − 0.5R (+ charges)
4. Lock ≥ 0 hone par `EST_STOCK_CHARGES / qty` (₹65/qty) joda jaata hai (`exits.py:49`, `stock_intraday.py:121`).
5. SL sirf upar khiskta hai (`stock_intraday.py:123`).
6. Exit reason: TRAIL_EXIT / LADDER_EXIT / STOP_LOSS_HIT (`stock_intraday.py:125-126`).
7. Koi fixed target nahi (`config.py:210`).

**Square-off:** 14:45 (`config.py:194`) — `manage_position` ka pehla check (`stock_intraday.py:116`). Agli poll par MARKET exit. Engine 15:20 tak poll karta hai (`stock_engine.py:327`). **14:55 ka koi setting nahi hai.**

**R4:** same ladder lekin **charges nahi jode jaate** (`stock_lab.py:125`); target = [ORB-H, PDH, 2R] mein se sabse paas wala, jo ≥ 1.5R door ho (`stock_lab.py:341`). Square-off 14:45 (SP). **[FARK: live mein target nahi]**

---

## Section 2 — Dry run: ₹1,000 LONG, SL 0.5%, capital ₹50,000

**Maana gaya:** ₹50k pledge margin hai (cash 0). Agar ₹50k cash hai aur pledge 0, toh stock bucket = 0 aur qty = 0 → **trade hi nahi hoga** (`capital.py:73`).

| Item | LIVE code ka hisaab | Value |
|---|---|---|
| Risk ₹ | min(0.6% × 50,000, 300) | **₹300** |
| SL distance | 0.5% × 1,000 | ₹5.00 |
| Qty by risk | ⌊300 ÷ 5⌋ | 60 |
| Stock bucket | 50,000 × 0.3 | ₹15,000 |
| Qty by margin | ⌊15,000 × 5 ÷ 1,000⌋ | 75 |
| **Qty** | min(60, 75) | **60 shares** |
| Required margin (5×) | 60 × 1,000 ÷ 5 | **₹12,000** |
| Initial SL | 1,000 − 5 | **₹995.00** |
| Open risk registered | 300 + 65 | ₹365 |
| Trail @ +0.5R (peak 1,002.50) | entry − 0.5R | **₹997.50** |
| Trail @ +1R (peak 1,005) | entry + 65/60 | **₹1,001.08** |
| Trail @ +2R (peak 1,010) | entry + 1R + 1.08 | **₹1,006.08** |
| Trail @ +4R (peak 1,020) | entry + 3.5R + 1.08 | **₹1,018.58** |
| Trail @ +5R (peak 1,025) | peak − 0.5R + 1.08 | ₹1,023.58 |
| Charges, 2 orders (entry 1,000 / exit 1,000) | `equity_charges` (`stock_intraday.py:143`) | **₹68.35** |
| Charges if SL hit (exit 995) | | ₹68.26 → net loss ≈ **−₹368** |

**Note:**
- R4 backtest mein ladder ke prices bina charges ke hain: 997.50 / 1,000.00 / 1,005.00 / 1,017.50.
- `EST_STOCK_CHARGES` = ₹65, jabki asli 2-order charge ₹68.35 hai (thoda kam aanka gaya hai).

**Is setup mein risk gates kya karte hain:**
- **Doosra trade saath mein:** stock day cap = min(1.2% × 50k, 700) = ₹600 (`capital.py:68`). Pehla trade khula ho toh room = 600 − 365 = ₹235 < ₹365 → **doosra trade block**.
- **Din ka doosra trade:** charge budget = ₹200. Pehle trade ke ₹68 ke baad: 68 + 65 + 70 (options reserve) = ₹203 > ₹200 → **block**.
- **Nateeja: abhi ₹50k par stock engine din mein sirf 1 trade le sakta hai.** R4 backtest (26 trades / 13 din, kuch dino mein 4) yeh limit model nahi karta. Isliye backtest ka ₹+3,443 live mein is form mein milna mumkin nahi.

---

## Section 3 — 1–2 saal ke R4 backtest ke liye data

**Local files** (`data/`, sirf naam/size dekhe, content nahi):

| File | Kya hai | Range | Size |
|---|---|---|---|
| `replay_cache_1m_2026-10-29_2026-11-27.pkl` | **Stocks** 1-min + daily, 236 tokens (218 mein data) | 21 sessions | 121.6 MB |
| `trend_lab_prep.pkl` | upar wale se bana 5m/VWAP/EMA cache | same 21 din | 33.9 MB |
| `bt_long_20241125_20261127.pkl` | **NIFTY**/VIX/BEES/futures 1-min — stocks nahi | 2 saal | 43.1 MB |
| `bt_long_20260824_20261127.pkl` | NIFTY etc. | 3 mahine | 5.6 MB |
| `bt_cache.pkl` | NIFTY etc. | 28 Oct – 27 Nov 2026 | 8.2 MB |
| baaki `*.pkl`, `forecasts/` | results / reports | — | chhote |

**Kya `stock_lab.py` abhi 1–2 saal chala sakta hai? Nahi.**
1. Stock intraday data sirf 21 din ka hai. `_load_data` sabse naya `replay_cache_1m_*` hi uthata hai (`stock_lab.py:622`).
2. `_load_nifty` `bt_cache.pkl` (1 mahina) padhta hai (`stock_lab.py:671`). 2 saal ka NIFTY `bt_long_20241125_20261127.pkl` mein maujood hai, bas path badalna hoga.
3. Walk-forward mode nahi hai: `--grid` poore data par chalta hai (`stock_lab.py:687`), year-1 chuno / year-2 parkho wala split nahi.
4. **Pehle Angel One se fetch karna padega:** `connector.get_candles` (`angel_connector.py:131-162`) FIVE_MINUTE + ONE_DAY, ~218 stocks × 2 saal, chunks mein.
   - Throttle 0.4 sec (`angel_connector.py:140`) aur rate-limit backoff pehle se hai.
   - Angel ki per-request date-range limit (5-min ~100 din, 1-min ~30 din — Angel docs se verify karna) ke hisaab se ~8 chunks/stock ≈ **~1,750 calls ≈ 12–15 min**.
   - Strategy 5m par hai, isliye 1-min ki zaroorat nahi.
5. **Dhyan:**
   - Aaj ki F&O list 2024 se alag hai (survivorship bias).
   - Split/bonus wale stocks ke candles check karne padenge.
   - Charge budget aur risk room ko backtest mein model karna padega (Section 2).

---

## Section 4 — 5 planned upgrades: kya hai vs kya missing

### U1 — Live ORB ko R4 se replace karna
**Pehle se hai:**
- R4 logic: `stock_lab.py:242-330`
- NIFTY filter function: `stock_lab.py:151`
- Liquidity/circuit filters: `stock_engine.py:80-88`, `:143`
- Live 5m bar builder: `stock_engine.py:158-185`
- Scan ke waqt aaj ki 5m candles seed hoti hain: `stock_engine.py:119-130`
- NIFTY 1-min live feed (`data_stream.py`, `main.py:157`); PDH/PDL ke liye daily candles (`main.py:95-98`)

**Missing:**
- `evaluate_entry` mein retest rules: VWAP touch tolerance, body, close position, 1.2× pichhli 10 candles ka volume.
- Target logic (ORB-H / PDH / 2R ≥ 1.5R). Abhi `STOCK_TARGET_RR = 0` hai.
- R4 SL formula.
- Gap 0.3–5% filter aur gap se ranking.
- Stock engine tak NIFTY % (prev close + live spot) pahunchane ka getter — main ke paas NIFTY prev close stored nahi hai.
- VWAP trend 5m closes par aur 09:15 se gina jaaye (abhi har tick par, scan ke baad se).
- VWAP source ka faisla: exchange `avgPrice` ya apna typical-price VWAP.
- Backtest-live parity test: same din, same trades.

### U2 — Ladder-only + broker par SL-Limit + modifyOrder
**Pehle se hai:**
- Ladder: `exits.py:35`, `stock_intraday.py:118-127`, `config.py:212-214`
- LADDER mode mein partial chalta hi nahi

**Missing:**
- Dead partial code hatana: `stock_intraday.py:128-140`, `stock_engine.py:288-292`, `config.py:210-211`.
- Connector mein sirf MARKET order hai (`angel_connector.py:167-194`). Chahiye:
  - `STOPLOSS` variety + `STOPLOSS_LIMIT` ordertype + trigger price
  - `modifyOrder` wrapper
  - alag `cancelOrder` wrapper (abhi sirf `wait_for_fill` ke andar hai, `:218`)
- Tick size (0.05) rounding.
- Ladder step badalne par hi modify ho, rate-limit ke andar.
- **Exit se pehle SL cancel confirm** — warna double exit = ulti position (AUDIT.md khatra A).
- Gap mein SL-L fill na ho toh fallback.
- Reconciliation mein pending SL orders ki jaanch (abhi sirf positions dekhta hai, `main.py:241-262`).
- Positions/SL order IDs disk par save karna (restart ke liye).
- `tests/fake_broker.py` mein naye methods aur chaos tests.

### U3 — Dynamic sizing (% equity, ₹500 floor, manual max cap)
**Pehle se hai:**
- `capital.py:48-87`: equity se % risk, ABS cap; LIVE mein Angel funds; loss par limits chhoti hoti hain; startup + 08:50 par chalta hai.

**Missing:**
- Stock ka apna `STOCK_ABS_MAX_RISK` config (abhi `ABS_MAX_RISK_PER_TRADE/2` = ₹300 hardcoded divisor, `capital.py:65`).
- **₹500 floor abhi ke ₹300 cap se upar hai.** Floor lagane se stock day cap (₹600) mein ek hi trade fit hoga — day cap ko bhi saath mein scale karna padega (`capital.py:68`).
- Stock bucket ka source: abhi sirf pledge × 0.3 (`capital.py:73`); cash account par 0 aata hai.
- Per-stock MIS leverage: abhi fixed 5× (`config.py:215`).
- Charge budget ₹200 aur options reserve ₹70 ko capital/options-OFF ke hisaab se badalna (`config.py:114`, `:218`). Options reserve ka source `order_manager.py:461`.

### U4 — `nse_holidays.json` + 09:16 tick verification
**Pehle se hai:**
- Feed-time wala check, 09:20–10:00 (`main.py:301-311`, `:329-331`)
- Weekday check (`stock_engine.py:327`)

**Missing:**
- JSON file aur uska loader.
- Stock engine `is_market_closed` / holiday flag padhe — scan aur poll dono rukein.
- 09:16 par live tick verify (abhi 09:20 ke baad).
- Holiday par 08:50 prep aur scan skip ho.

### U5 — 14:55 square-off + 0.1% buffered LIMIT order
**Pehle se hai:**
- Square-off time config mein (`config.py:194`), check `stock_intraday.py:116`
- Poll 15:20 tak (`stock_engine.py:327`)
- Exit retry + pause (`stock_engine.py:263-268`)

**Missing:**
- Time 14:55 karna (config + R4 `SP.squareoff` dono mein, taaki parity rahe).
- Connector mein LIMIT order: price = LTP × (1 ± 0.001), tick par round.
- Fill na ho toh re-price loop, aur ek deadline (jaise 14:58) ke baad MARKET fallback. Abhi `wait_for_fill` 8 sec baad cancel karke fail return karta hai (`angel_connector.py:196-240`).
- 14:55 + 5-sec poll + 8-sec fill wait × 3 positions ke liye timing ka hisaab.
- Broker ka apna MIS auto square-off (~15:15–15:20, extra charge) backup hai, plan nahi.

---

## Section 5 — Implementation order (ek-ek karke, safety todne bina)

| Phase | Kya | Kyun is order mein | Done ki shart |
|---|---|---|---|
| **1. Data + 2-saal walk-forward (sirf backtest)** | Angel se 5m + daily stock fetch script; `stock_lab` mein 2-saal NIFTY loader; walk-forward (saal-1 chuno, saal-2 parkho); 14:55 square-off; charge budget + risk room model | Live code ko chhuye bina pata chale ki R4 ka asli edge hai ya nahi | R4 saal-2 (anjaan data) mein charges ke baad positive. **Nahi hai toh ruk jao, port mat karo.** |
| **2. Holiday guard + options OFF** | `nse_holidays.json`; stock engine holiday flag padhe; 09:16 check; options engine band karne ka saaf switch + stock ka options reserve hatana | Chhota, independent, risk kam karta hai | Holiday din ka test; options OFF par stock room/charge budget sahi |
| **3. R4 ko live engine mein port** | `evaluate_entry` R4 rules; gap scan; NIFTY getter; 5m-close VWAP trend; target; partial code hatana; unit tests | Strategy pehle sahi ho, execution baad mein | Replay (`replay_paper.py`) mein live code = `stock_lab` trades; 2–4 hafte paper |
| **4. Dynamic sizing** | Stock ke apne floor/cap; bucket source (cash/pledge); day cap aur charge budget scale; tests | Strategy tike tabhi size badhao | Unit tests: ₹30k / 50k / 1L par qty, caps, gates |
| **5. Execution hardening** | Buffered LIMIT + escalation; 14:55 square-off; broker SL-L + modifyOrder + cancel-before-exit; positions disk par; fake-broker chaos tests | Safety framework ko sabse zyada chhuta hai — sabse aakhir mein, sabse zyada tests ke saath | Saare chaos tests pass; tab bhi `LIVE_TRADING_ENABLED` aapka manual faisla |
