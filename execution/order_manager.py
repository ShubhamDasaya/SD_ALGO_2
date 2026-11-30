"""
===============================================================================
NIFTY 50 OPTIONS ORDER & RISK EXECUTION MANAGER
===============================================================================
1. OPTION BUYING   : real ATM/ITM contract + real premium, SL sized from ₹ risk,
                     spot-level invalidation, 1:2 target, break-even at +1R,
                     trail after +1.5R, theta time-stop.
2. HEDGED SELLING  : Iron Condor / Bull-Put / Bear-Call from LIVE premiums.
                     Short strikes outside expected move (ATM straddle).
                     LIVE: wings bought FIRST, shorts second; any failed leg ->
                     already-filled legs are unwound. Exit: shorts bought back
                     FIRST, wings sold after.
3. LIVE orders count only after the exchange confirms 'complete'.
4. PAPER mode uses the same real quotes; if no broker quotes are available it
   falls back to a clearly-labelled SIMULATED premium model.
5. Circuit breakers: options daily cap, consecutive losses, max trades,
   whole-bot daily/monthly cap (shared RiskLedger), 14:45 square-off.
===============================================================================
"""

import math
import logging
import threading
import time
from datetime import datetime, date
from typing import Optional, Dict, List
from config import Config
from execution.risk_ledger import get_ledger
from strategy.exits import ladder_stop_price

logger = logging.getLogger("OptionsOrderManager")


class OrderManager:
    EST_BUY_CHARGES = 70.0       # ≈ broker charges of one option-buy round trip (2 orders + STT/fees)
    EST_SPREAD_CHARGES = 120.0   # ≈ 2-leg credit spread round trip (4 orders)
    def __init__(self, broker: str = Config.BROKER, mode: str = Config.ENVIRONMENT,
                 connector=None, instruments=None):
        self.broker = broker.upper()
        self.mode = mode.upper()
        self.angel_client = connector
        self.instruments = instruments
        self.ledger = get_ledger()
        self.stream_ref = None

        self.active_position: Optional[Dict] = None
        self.consecutive_losses = 0
        self.trades_today = 0
        self.daily_gross_pnl = 0.0
        self.daily_total_taxes = 0.0
        self.daily_realized_pnl = 0.0
        self.trades_history: List[Dict] = []
        self.kill_switch_active = False
        self.is_paused = False
        self.current_strategy_mode = Config.DEFAULT_STRATEGY_MODE
        self.total_capital = Config.TOTAL_PORTFOLIO_CAPITAL
        self.margin_deployed = 0.0
        self._day = date.today()
        self._lock = threading.RLock()
        self._clock = datetime.now          # overridable in tests

        # Angel account cache (dashboard)
        self._angel_cache_time = 0.0
        self._angel_cache_ttl = 30.0
        self._cached_real_cash = 0.0
        self._cached_real_collateral = 0.0
        self._cached_real_holdings_val = 0.0
        self._cached_real_inv_val = 0.0
        self._cached_real_holding_pnl = 0.0
        self._cached_real_holding_pnl_pct = 0.0
        self._cached_holdings_list: List[Dict] = []
        self._cached_real_positions_list: List[Dict] = []
        self._cached_real_trades_list: List[Dict] = []
        self._angel_fetch_in_progress = False

        self._restore_today()
        if self.mode == "PAPER_TRADING":
            logger.info("🛡️ [PAPER TRADING] Real quotes used for pricing. Broker order dispatch BLOCKED.")

    def _restore_today(self):
        """Rebuild today's counters from the journal so a restart can't bypass the daily rules."""
        self.trades_today = self.ledger.entries_today("OPTIONS")
        self.consecutive_losses = self.ledger.loss_streak("OPTIONS")
        self.daily_realized_pnl = self.ledger.daily_net.get("OPTIONS", 0.0)
        if self.consecutive_losses >= Config.MAX_CONSECUTIVE_LOSSES or \
                self.daily_realized_pnl <= -Config.MAX_DAILY_LOSS_INR:
            self.kill_switch_active = True
        if self.trades_today:
            logger.info(f"Options today (restored): {self.trades_today} trades, loss streak {self.consecutive_losses}, "
                        f"net ₹{self.daily_realized_pnl:+.0f}{' -> KILL SWITCH ON' if self.kill_switch_active else ''}")

    @property
    def monthly_realized_pnl(self) -> float:
        return self.ledger.monthly_net

    @property
    def one_lot(self) -> int:
        return self.instruments.nifty_lot_size(Config.LOT_SIZE) if self.instruments else Config.LOT_SIZE

    @property
    def lot_qty(self) -> int:                    # spreads: 1 lot
        return self.one_lot * Config.MAX_LOTS

    # ------------------------------------------------------------------
    # GATES
    # ------------------------------------------------------------------
    def _roll_day(self):
        if date.today() != self._day:
            self._day = date.today()
            self.trades_today = 0
            self.consecutive_losses = 0
            self.daily_gross_pnl = self.daily_total_taxes = self.daily_realized_pnl = 0.0
            self.kill_switch_active = False
            self.trades_history = []

    def can_open_new_trade(self, now: Optional[datetime] = None) -> bool:
        self._roll_day()
        now = now or self._clock()
        if now.weekday() >= 5:
            return False
        if not (Config.SESSION_START_TIME <= now.time() <= Config.LAST_NEW_ENTRY_TIME):
            return False
        if self.stream_ref is not None and getattr(self.stream_ref, "is_market_closed", False):
            return False
        if getattr(self.stream_ref, "is_simulated", False) and not (
                self.mode == "PAPER_TRADING" and Config.ALLOW_SIMULATED_PAPER):
            logger.error("Trade blocked: market feed is SIMULATED (not real market data).")
            return False
        if self.is_paused or self.kill_switch_active or self.active_position is not None:
            return False
        if not self.ledger.can_trade(est_charges=self.EST_BUY_CHARGES):
            return False
        if self.trades_today >= Config.MAX_TRADES_PER_DAY:
            return False
        if self.consecutive_losses >= Config.MAX_CONSECUTIVE_LOSSES:
            self.kill_switch_active = True
            return False
        if self.daily_realized_pnl <= -Config.MAX_DAILY_LOSS_INR:
            self.kill_switch_active = True
            return False
        return True

    # ------------------------------------------------------------------
    # QUOTES
    # ------------------------------------------------------------------
    def _ltps(self, tokens: List[str]) -> Dict[str, float]:
        if not self.angel_client or not tokens:
            return {}
        q = self.angel_client.get_quotes({"NFO": tokens}, mode="LTP")
        return {t: float(v.get("ltp") or 0) for t, v in q.items() if float(v.get("ltp") or 0) > 0}

    def _contract(self, strike: int, opt_type: str) -> Optional[Dict]:
        if self.instruments:
            return self.instruments.get_option(strike, opt_type)
        return None

    @staticmethod
    def _mins_left(now: datetime) -> float:
        """Minutes until 15:30 market close (time-value proxy for simulated pricing)."""
        close = datetime.combine(now.date(), datetime.strptime("15:30", "%H:%M").time())
        return max((close - now.replace(tzinfo=None)).total_seconds() / 60.0, 5.0)

    @staticmethod
    def _sim_premium(spot: float, strike: int, opt_type: str, minutes_left: float = 240.0) -> float:
        """Fallback only (no broker quotes). Crude intrinsic + time-value curve."""
        intrinsic = max(spot - strike, 0) if opt_type == "CE" else max(strike - spot, 0)
        atm_tv = 0.0042 * spot * math.sqrt(max(minutes_left, 5) / 375.0)  # ~105 pts ATM at 25k
        width = max(atm_tv * 1.6, 20.0)                                   # ~1 expected-move
        tv = atm_tv * math.exp(-((spot - strike) / width) ** 2)
        return round(max(intrinsic + tv, 0.5), 2)

    # ------------------------------------------------------------------
    # LIVE ORDER HELPERS
    # ------------------------------------------------------------------
    def _is_live(self) -> bool:
        return self.mode == "LIVE_TRADING" and self.angel_client is not None

    def _send(self, leg: Dict, is_buy: bool, qty: int) -> Dict:
        res = self.angel_client.place_order("NFO", leg["symbol"], leg["token"], qty, is_buy)
        side = "BUY" if is_buy else "SELL"
        if res.get("partial") or res.get("unknown"):
            self.kill_switch_active = True
            self.ledger.global_halt = True               # unknown broker state: stop EVERYTHING
            logger.critical(f"🚨 {leg['symbol']}: fill state partial/unknown — bot HALTED, verify in Angel One app!")
        if res.get("ok"):
            logger.info(f"✅ LIVE {side} {leg['symbol']} x{qty} filled @ {res.get('avg_price')}")
        else:
            logger.error(f"❌ LIVE {side} {leg['symbol']} x{qty} FAILED: {res.get('status')} {res.get('message')}")
        return res

    # ------------------------------------------------------------------
    # 1. OPTION BUYING
    # ------------------------------------------------------------------
    def place_option_buy_order(self, option_type: str, spot_entry: float, spot_sl: float,
                               strategy: str = "TREND_MOMENTUM") -> bool:
        with self._lock:
            if not self.can_open_new_trade():
                return False
            opt_type = option_type.upper()
            atm = int(round(spot_entry / 50.0) * 50)
            first = atm
            if Config.STRIKE_SELECTION_MODE == "ITM_1":
                first = atm - 50 if opt_type == "CE" else atm + 50
            step = 50 if opt_type == "CE" else -50          # moving OTM
            lot = self.one_lot
            chosen = None
            for i in range(Config.BUY_OTM_FALLBACK_STRIKES + 1):
                strike = first + i * step
                leg = self._contract(strike, opt_type) or {"symbol": f"NIFTY {strike} {opt_type}", "token": "0",
                                                           "strike": strike, "type": opt_type}
                prem = self._ltps([leg["token"]]).get(leg["token"], 0.0) if leg["token"] != "0" else 0.0
                simulated = prem <= 0
                if simulated:
                    if self._is_live():
                        logger.error(f"Live buy: no real quote for {leg['symbol']}.")
                        continue
                    prem = self._sim_premium(spot_entry, strike, opt_type, self._mins_left(self._clock()))
                if prem < Config.BUY_MIN_PREMIUM:
                    break
                if prem <= Config.BUY_MAX_PREMIUM and prem * lot <= Config.CAPITAL_OPTIONS_BUY:
                    chosen = (strike, leg, prem, simulated)
                    break
                logger.info(f"{leg['symbol']} ₹{prem:.1f} x {lot} = ₹{prem*lot:,.0f} > cash bucket, trying next OTM strike")
            if not chosen:
                logger.warning("Buy skipped: no strike fits the cash bucket / premium limits.")
                return False
            strike, leg, prem, simulated = chosen

            # Lots from the ₹ risk budget (and cash); then SL in premium pts =
            # min(risk budget per unit, delta-approx distance to the spot invalidation)
            struct_pts = 0.5 * abs(spot_entry - spot_sl) + 2.0
            lots = max(1, min(Config.MAX_LOTS_CAP,
                              int(Config.BUY_RISK_PER_TRADE_INR // (max(struct_pts, 4.0) * lot)),
                              int(Config.CAPITAL_OPTIONS_BUY // (prem * lot))))
            qty = lots * lot
            risk_pts = Config.BUY_RISK_PER_TRADE_INR / qty
            sl_pts = round(max(min(risk_pts, struct_pts), 4.0), 2)
            worst = sl_pts * qty + self.EST_BUY_CHARGES          # loss at the planned SL (disaster stop = tail cap)
            if not self.ledger.can_trade(est_charges=self.EST_BUY_CHARGES, new_risk=worst, engine="OPTIONS"):
                return False

            entry = prem
            if self._is_live():
                r = self._send(leg, True, qty)
                if not r.get("ok"):
                    return False
                entry = r.get("avg_price") or prem

            self.active_position = {
                "order_id": f"BUY_{int(time.time())}", "type": "OPTION_BUYING", "strategy": strategy,
                "symbol": leg["symbol"], "token": leg["token"], "option_type": opt_type, "strike": strike,
                "qty": qty, "entry_premium": round(entry, 2), "current_premium": round(entry, 2),
                "risk_pts": sl_pts, "initial_sl": round(entry - sl_pts, 2), "current_sl": round(entry - sl_pts, 2),
                "tp_price": None,
                "be_active": False, "spot_entry": spot_entry, "spot_sl": spot_sl,
                "entry_time": self._clock().strftime("%H:%M:%S"), "bars_held": 0, "unrealized_pnl": 0.0,
                "max_premium": entry, "simulated_pricing": simulated,
            }
            self.margin_deployed = entry * qty
            self.ledger.register_open("OPTIONS", "OPTIONS", worst)
            self.trades_today += 1
            logger.info(f"🚀 [OPTION BUY] {leg['symbol']} x{qty} @ ₹{entry:.2f}{' (SIMULATED PRICE)' if simulated else ''} | "
                        f"SL ₹{entry - sl_pts:.2f} (-₹{sl_pts*qty:.0f}) | profit ladder {Config.BUY_LADDER}, "
                        f"trail {Config.BUY_LADDER_TRAIL}R | spot SL {spot_sl:.1f}")
            return True

    # ------------------------------------------------------------------
    # 2. HEDGED OPTION SELLING
    # ------------------------------------------------------------------
    def _build_spread_legs(self, spot: float, structure: str, short_strike: Optional[int] = None):
        atm = int(round(spot / 50.0) * 50)
        ce_atm, pe_atm = self._contract(atm, "CE"), self._contract(atm, "PE")
        quotes = self._ltps([c["token"] for c in (ce_atm, pe_atm) if c])
        straddle = (quotes.get(ce_atm["token"], 0) if ce_atm else 0) + (quotes.get(pe_atm["token"], 0) if pe_atm else 0)
        simulated = straddle <= 0
        ml = self._mins_left(self._clock())
        if simulated:
            straddle = self._sim_premium(spot, atm, "CE", ml) + self._sim_premium(spot, atm, "PE", ml)
        dist = max(straddle * Config.SELL_EM_MULTIPLIER, Config.SELLING_SHORT_OTM_PTS)
        short_ce = int(math.ceil((spot + dist) / 50.0) * 50)
        short_pe = int(math.floor((spot - dist) / 50.0) * 50)
        if short_strike:
            short_ce = short_pe = int(short_strike)
        w = Config.SELL_WING_WIDTH_PTS
        legs = []
        if structure in ("IRON_CONDOR", "BULL_PUT_SPREAD"):
            legs += [("hedge_pe", short_pe - w, "PE", True), ("short_pe", short_pe, "PE", False)]
        if structure in ("IRON_CONDOR", "BEAR_CALL_SPREAD"):
            legs += [("hedge_ce", short_ce + w, "CE", True), ("short_ce", short_ce, "CE", False)]
        out = []
        for name, k, t, is_buy in legs:
            c = self._contract(k, t) or {"symbol": f"NIFTY {k} {t}", "token": "0", "strike": k, "type": t}
            out.append({"name": name, "strike": k, "type": t, "is_buy": is_buy, "symbol": c["symbol"], "token": c["token"]})
        lt = self._ltps([l["token"] for l in out if l["token"] != "0"])
        for l in out:
            p = lt.get(l["token"], 0.0)
            if p <= 0:
                simulated = True
                p = self._sim_premium(spot, l["strike"], l["type"], ml)
            l["entry"] = round(p, 2)
        return out, straddle, simulated

    def _estimate_margin(self, legs: List[Dict], qty: int) -> float:
        if self.angel_client and all(l["token"] != "0" for l in legs):
            try:
                res = self.angel_client.smart_api.getMarginApi({"positions": [
                    {"exchange": "NFO", "qty": qty, "price": 0, "productType": "INTRADAY", "token": l["token"],
                     "tradeType": "BUY" if l["is_buy"] else "SELL", "orderType": "MARKET"} for l in legs]})
                m = float(((res or {}).get("data") or {}).get("totalMarginRequired") or 0)
                if m > 0:
                    return m
            except Exception as e:
                logger.debug(f"getMarginApi: {e}")
        # Margin API unavailable -> conservative flat estimate for a hedged NIFTY spread / condor
        return 32000.0

    def place_hedged_selling_order(self, spot_entry: float, structure: str = "IRON_CONDOR",
                                   short_strike: Optional[int] = None) -> bool:
        with self._lock:
            if not self.can_open_new_trade():
                return False
            if not self.ledger.can_trade(est_charges=self.EST_SPREAD_CHARGES * (2 if structure == "IRON_CONDOR" else 1)):
                return False
            qty = self.lot_qty
            legs, straddle, simulated = self._build_spread_legs(spot_entry, structure, short_strike)
            if simulated and self._is_live():
                logger.error("Live sell aborted: missing real quotes for one or more legs.")
                return False
            credit = round(sum(-l["entry"] if l["is_buy"] else l["entry"] for l in legs), 2)
            if credit < Config.SELL_MIN_NET_CREDIT_PTS:
                logger.info(f"Sell skipped: net credit {credit:.1f} pts < {Config.SELL_MIN_NET_CREDIT_PTS} (not worth the risk/costs).")
                return False
            margin = self._estimate_margin(legs, qty)
            if margin > Config.CAPITAL_OPTIONS_SELL:
                logger.warning(f"Sell skipped: margin ₹{margin:,.0f} > bucket ₹{Config.CAPITAL_OPTIONS_SELL:,.0f}")
                return False
            planned_loss = min(credit * Config.SELL_STOP_LOSS_PCT * qty, Config.SELL_MAX_LOSS_INR)
            if not self.ledger.can_trade(new_risk=planned_loss + self.EST_SPREAD_CHARGES, engine="OPTIONS"):
                return False

            if self._is_live():
                filled = []
                for l in sorted(legs, key=lambda x: not x["is_buy"]):      # BUY wings first
                    r = self._send(l, l["is_buy"], qty)
                    if not r.get("ok"):
                        logger.error("Unwinding already-filled legs after failure...")
                        for f in sorted(filled, key=lambda x: x["is_buy"]):  # close shorts first
                            u = self._send(f, not f["is_buy"], qty)
                            if not u.get("ok"):
                                self.kill_switch_active = True
                                self.ledger.global_halt = True
                                logger.critical(f"🚨 UNWIND FAILED for {f['symbol']} — possible NAKED position. "
                                                f"Bot HALTED. Close it in the Angel One app NOW.")
                        return False
                    l["entry"] = r.get("avg_price") or l["entry"]
                    filled.append(l)
                credit = round(sum(-l["entry"] if l["is_buy"] else l["entry"] for l in legs), 2)

            max_loss_inr = min(credit * Config.SELL_STOP_LOSS_PCT * qty, Config.SELL_MAX_LOSS_INR)
            pos = {
                "order_id": f"SELL_{int(time.time())}", "type": "HEDGED_SELLING", "strategy": structure,
                "symbol": " / ".join(f"{'+' if l['is_buy'] else '-'}{l['strike']}{l['type']}" for l in legs),
                "legs": legs, "qty": qty, "entry_credit_pts": credit, "entry_premium": credit,
                "current_premium": credit, "current_decay_pts": 0.0, "straddle_pts": round(straddle, 2),
                "target_pnl": round(credit * Config.SELL_PROFIT_TARGET_PCT * qty, 2),
                "max_loss_inr": round(max_loss_inr, 2), "margin_est": round(margin, 0),
                "spot_entry": spot_entry, "entry_time": self._clock().strftime("%H:%M:%S"),
                "bars_held": 0, "unrealized_pnl": 0.0, "simulated_pricing": simulated, "peak_pnl": 0.0,
            }
            for l in legs:
                pos[l["name"]] = l["strike"]
            self.active_position = pos
            self.ledger.register_open("OPTIONS", "OPTIONS", max_loss_inr + self.EST_SPREAD_CHARGES)
            self.margin_deployed = margin
            self.trades_today += 1
            logger.info(f"🛡️ [HEDGED SELL] {structure} {pos['symbol']} x{qty} | credit {credit:.1f} pts (₹{credit*qty:,.0f})"
                        f"{' (SIMULATED PRICES)' if simulated else ''} | target ₹{pos['target_pnl']:.0f} | "
                        f"max loss ₹{max_loss_inr:.0f} | margin ~₹{margin:,.0f}")
            return True

    # ------------------------------------------------------------------
    # 3. POSITION MONITOR (called every closed 1-min candle)
    # ------------------------------------------------------------------
    def update_position_state(self, current_spot: float, current_time: datetime) -> Optional[dict]:
        with self._lock:
            pos = self.active_position
            if not pos:
                return None
            pos["bars_held"] += 1
            qty = pos["qty"]
            t = current_time.time()
            mins_left = self._mins_left(current_time)

            if pos["type"] == "OPTION_BUYING":
                p = self._ltps([pos["token"]]).get(pos["token"], 0.0) if pos["token"] != "0" else 0.0
                if p <= 0 and not pos.get("simulated_pricing"):
                    p = pos["current_premium"]          # quote glitch: keep last REAL price, never simulate
                    pos["stale_quotes"] = pos.get("stale_quotes", 0) + 1
                elif p <= 0:
                    p = self._sim_premium(current_spot, pos["strike"], pos["option_type"], mins_left)
                else:
                    pos["stale_quotes"] = 0
                pos["current_premium"] = round(p, 2)
                pos["max_premium"] = max(pos["max_premium"], p)
                pos["unrealized_pnl"] = round((p - pos["entry_premium"]) * qty, 2)
                if t >= Config.FORCE_EOD_SQUAREOFF:
                    return self._close_position("FORCE_EOD_SQUAREOFF")
                r = pos["risk_pts"]
                e = pos["entry_premium"]
                lvl = ladder_stop_price(e, r, pos["max_premium"], True, Config.BUY_LADDER,
                                        Config.BUY_LADDER_TRAIL, self.EST_BUY_CHARGES / qty)
                if lvl is not None and lvl > pos["current_sl"]:
                    pos["current_sl"] = round(lvl, 2)
                    if not pos["be_active"] and lvl >= e:
                        pos["be_active"] = True
                        logger.info(f"🛡️ [BREAK-EVEN] SL -> cost + charges ₹{pos['current_sl']} (trade can't lose now)")
                if p <= pos["current_sl"]:
                    locked = pos["current_sl"] - e
                    reason = ("TRAIL_EXIT" if locked > self.EST_BUY_CHARGES / qty + 0.01 else
                              "BREAK_EVEN_EXIT" if locked >= 0 else
                              "LADDER_EXIT" if pos["current_sl"] > pos["initial_sl"] + 1e-6 else "STOP_LOSS_HIT")
                    return self._close_position(reason)
                spot_bad = current_spot < pos["spot_sl"] if pos["option_type"] == "CE" else current_spot > pos["spot_sl"]
                if spot_bad:
                    return self._close_position("SPOT_INVALIDATION")
                if Config.BUYING_THETA_TIMEOUT_MINS and pos["bars_held"] >= Config.BUYING_THETA_TIMEOUT_MINS \
                        and pos["max_premium"] < pos["entry_premium"] + 0.5 * r:
                    return self._close_position("THETA_TIMEOUT")

            elif pos["type"] == "HEDGED_SELLING":
                legs = pos["legs"]
                lt = self._ltps([l["token"] for l in legs if l["token"] != "0"])
                for l in legs:
                    if lt.get(l["token"]):
                        l["ltp"] = lt[l["token"]]
                    elif pos.get("simulated_pricing") or "ltp" not in l:
                        l["ltp"] = l.get("ltp") or (self._sim_premium(current_spot, l["strike"], l["type"], mins_left)
                                                    if pos.get("simulated_pricing") else l["entry"])
                    # else: keep the last real ltp of this leg
                cost_to_close = sum(-l["ltp"] if l["is_buy"] else l["ltp"] for l in legs)
                pnl = (pos["entry_credit_pts"] - cost_to_close) * qty
                pos["current_premium"] = round(cost_to_close, 2)
                pos["current_decay_pts"] = round(pos["entry_credit_pts"] - cost_to_close, 2)
                pos["unrealized_pnl"] = round(pnl, 2)
                if t >= Config.FORCE_EOD_SQUAREOFF:
                    return self._close_position("FORCE_EOD_SQUAREOFF")
                pos["peak_pnl"] = max(pos.get("peak_pnl", 0.0), pnl)
                if pnl >= pos["target_pnl"]:
                    return self._close_position("TARGET_THETA_DECAY")
                credit_inr = pos["entry_credit_pts"] * qty
                if pos["peak_pnl"] >= 0.35 * credit_inr and pnl <= 0.10 * credit_inr:
                    return self._close_position("C2C_PROTECT")
                if pnl <= -pos["max_loss_inr"]:
                    return self._close_position("STOP_LOSS_BREACH")
                b = Config.SELL_SHORT_STRIKE_BUFFER_PTS
                if ("short_ce" in pos and current_spot >= pos["short_ce"] - b) or \
                   ("short_pe" in pos and current_spot <= pos["short_pe"] + b):
                    return self._close_position("SHORT_STRIKE_THREATENED")
            return None

    def risk_reserve_for_stocks(self, now: Optional[datetime] = None) -> float:
        """
        Risk room the stock engine must leave free so an option signal can still be taken:
        one option trade's planned loss while options may still trade today, else 0.
        (Found by backtest/live_sim.py: stocks filling the ₹ room blocked most option trades.)
        """
        now = now or self._clock()
        if (self.active_position is not None or self.kill_switch_active or self.is_paused
                or self.trades_today >= Config.MAX_TRADES_PER_DAY
                or self.consecutive_losses >= Config.MAX_CONSECUTIVE_LOSSES
                or now.time() > Config.BUY_ENTRY_END):
            return 0.0
        return Config.BUY_RISK_PER_TRADE_INR + self.EST_BUY_CHARGES

    def fast_check(self, current_spot: Optional[float] = None) -> Optional[dict]:
        """
        Every ~2 s between 1-min candles: DISASTER STOP only (premium beyond
        BUY_DISASTER_STOP_R x R, or a spread beyond BUY_DISASTER_STOP_R x its max loss).
        Normal SL / trailing stay on 1-min closes exactly as backtested; this only caps
        the tail when the market moves violently inside a minute.
        """
        with self._lock:
            pos = self.active_position
            if not pos or pos.get("exit_failed"):
                return None
            if pos["type"] == "OPTION_BUYING":
                if pos.get("simulated_pricing") or pos["token"] == "0":
                    return None
                p = self._ltps([pos["token"]]).get(pos["token"], 0.0)
                if p <= 0:
                    return None
                pos["current_premium"] = round(p, 2)
                pos["unrealized_pnl"] = round((p - pos["entry_premium"]) * pos["qty"], 2)
                if p <= pos["entry_premium"] - Config.BUY_DISASTER_STOP_R * pos["risk_pts"]:
                    logger.warning(f"⚡ DISASTER STOP: premium ₹{p} < entry - {Config.BUY_DISASTER_STOP_R}R")
                    return self._close_position("DISASTER_STOP")
            elif pos["type"] == "HEDGED_SELLING":
                legs = pos["legs"]
                lt = self._ltps([l["token"] for l in legs if l["token"] != "0"])
                if len(lt) < len(legs):
                    return None
                cost = sum(-lt[l["token"]] if l["is_buy"] else lt[l["token"]] for l in legs)
                pnl = (pos["entry_credit_pts"] - cost) * pos["qty"]
                if pnl <= -Config.BUY_DISASTER_STOP_R * pos["max_loss_inr"]:
                    for l in legs:
                        l["ltp"] = lt[l["token"]]
                    pos["unrealized_pnl"] = round(pnl, 2)
                    pos["current_premium"] = round(cost, 2)
                    logger.warning(f"⚡ DISASTER STOP on spread: ₹{pnl:.0f}")
                    return self._close_position("DISASTER_STOP")
            return None

    def expected_broker_positions(self) -> Dict[str, int]:
        """symbol -> signed qty the broker SHOULD show for this engine (LIVE reconciliation)."""
        pos = self.active_position
        if not pos or self.mode != "LIVE_TRADING":
            return {}
        if pos["type"] == "OPTION_BUYING":
            return {pos["symbol"]: pos["qty"]}
        return {l["symbol"]: (pos["qty"] if l["is_buy"] else -pos["qty"]) for l in pos["legs"]}

    # ------------------------------------------------------------------
    # CHARGES & CLOSE
    # ------------------------------------------------------------------
    @staticmethod
    def calculate_charges(legs: List[Dict], qty: int) -> dict:
        """legs: [{'buy': price, 'sell': price}] per leg (each leg = 2 orders)."""
        brokerage = 2 * len(legs) * Config.BROKERAGE_PER_ORDER
        buy_t = sum(l["buy"] for l in legs) * qty
        sell_t = sum(l["sell"] for l in legs) * qty
        stt = sell_t * Config.STT_SELL_PERCENT
        exch = (buy_t + sell_t) * Config.NSE_TURNOVER_PERCENT
        sebi = (buy_t + sell_t) * Config.SEBI_TURNOVER_PERCENT
        gst = (brokerage + exch + sebi) * Config.GST_PERCENT
        stamp = buy_t * Config.STAMP_DUTY_BUY_PERCENT
        slip = Config.REALISTIC_SLIPPAGE_PTS * qty * len(legs)
        total = brokerage + stt + exch + sebi + gst + stamp + slip
        return {"brokerage": round(brokerage, 2), "stt": round(stt, 2), "gst": round(gst, 2),
                "exchange": round(exch + sebi + stamp, 2), "slippage": round(slip, 2), "total_taxes": round(total, 2)}

    def _close_position(self, reason: str) -> dict:
        pos = self.active_position
        if not pos:
            return {}
        qty = pos["qty"]

        if self._is_live():
            if pos["type"] == "OPTION_BUYING":
                legs_to_close = [({"symbol": pos["symbol"], "token": pos["token"]}, False)]
            else:  # buy back shorts FIRST, then sell wings
                legs_to_close = [(l, True) for l in pos["legs"] if not l["is_buy"]] + \
                                [(l, False) for l in pos["legs"] if l["is_buy"]]
            for leg, is_buy in legs_to_close:
                r = self._send(leg, is_buy, qty)
                if not r.get("ok"):
                    r = self._send(leg, is_buy, qty)   # one retry
                if not r.get("ok"):
                    logger.critical(f"🚨 EXIT FAILED for {leg['symbol']} — CLOSE MANUALLY IN ANGEL ONE APP! Bot halted.")
                    self.kill_switch_active = True
                    pos["exit_failed"] = True
                    return {}

        if pos["type"] == "OPTION_BUYING":
            charge_legs = [{"buy": pos["entry_premium"], "sell": pos["current_premium"]}]
        else:
            charge_legs = [{"buy": (l.get("ltp", l["entry"]) if not l["is_buy"] else l["entry"]),
                            "sell": (l["entry"] if not l["is_buy"] else l.get("ltp", l["entry"]))} for l in pos["legs"]]
        charges = self.calculate_charges(charge_legs, qty)
        gross = round(pos["unrealized_pnl"], 2)
        ctx = pos.get("context") or {}
        reason = reason + "".join(f" | {ctx[k]}" for k in ("vol", "oi") if ctx.get(k))
        net = self.ledger.record("OPTIONS", self.mode, pos["symbol"], pos["type"],
                                 "BUY" if pos["type"] == "OPTION_BUYING" else "SELL", qty,
                                 pos["entry_premium"], pos["current_premium"], gross, charges["total_taxes"], reason,
                                 broker_charges=charges["total_taxes"] - charges["slippage"])
        self.daily_gross_pnl += gross
        self.daily_total_taxes += charges["total_taxes"]
        self.daily_realized_pnl += net
        self.margin_deployed = 0.0
        if net < 0:
            self.consecutive_losses += 1
            if self.consecutive_losses >= Config.MAX_CONSECUTIVE_LOSSES or self.daily_realized_pnl <= -Config.MAX_DAILY_LOSS_INR:
                self.kill_switch_active = True
                logger.warning("🚨 [OPTIONS KILL-SWITCH] Loss limit reached — options halted for today.")
        else:
            self.consecutive_losses = 0
        rec = {"order_id": pos["order_id"], "symbol": pos["symbol"], "type": pos["type"], "qty": qty,
               "entry_time": pos["entry_time"], "exit_time": self._clock().strftime("%H:%M:%S"),
               "entry_p": pos["entry_premium"], "exit_p": pos["current_premium"],
               "gross_pnl": gross, "total_taxes": charges["total_taxes"], "net_pnl": net,
               "net_realized_cash": net, "reason": reason}
        self.trades_history.append(rec)
        logger.info(f"📕 [CLOSED] {pos['symbol']} | {reason} | gross ₹{gross:+.2f} | charges ₹{charges['total_taxes']:.2f} | net ₹{net:+.2f}")
        self.active_position = None
        self.ledger.release("OPTIONS")
        return rec

    # ------------------------------------------------------------------
    # CONTROLS
    # ------------------------------------------------------------------
    def emergency_square_off_all(self) -> dict:
        with self._lock:
            if self.active_position:
                rec = self._close_position("MANUAL_EMERGENCY_SQUAREOFF")
                return {"status": "SUCCESS" if rec else "EXIT_FAILED", "record": rec}
        return {"status": "NO_POSITION", "message": "No active position was open."}

    def reset_kill_switch(self):
        self.kill_switch_active = False
        self.consecutive_losses = 0
        logger.info("🛡️ Options kill switch manually reset.")

    def set_strategy_mode(self, mode: str):
        if mode in ("HYBRID", "BUY_ONLY", "SELL_ONLY"):
            self.current_strategy_mode = mode

    def toggle_pause(self) -> bool:
        self.is_paused = not self.is_paused
        return self.is_paused

    def toggle_trading_mode(self, target_mode: str = None) -> str:
        if self.active_position is not None:
            logger.warning("Mode switch refused: close the open position first.")
            return self.mode
        if target_mode == "LIVE_TRADING" and not Config.LIVE_TRADING_ENABLED:
            logger.warning("LIVE refused: Config.LIVE_TRADING_ENABLED is False (hard lock in config.py).")
            return self.mode
        if target_mode in ("PAPER_TRADING", "LIVE_TRADING"):
            self.mode = target_mode
        else:
            self.mode = "LIVE_TRADING" if self.mode == "PAPER_TRADING" else "PAPER_TRADING"
        self.ledger.set_mode(self.mode)            # LIVE limits count LIVE trades only
        self.kill_switch_active = False
        self.trades_history = []
        self._restore_today()
        logger.warning(f"⚡ Options execution mode -> {self.mode}")
        return self.mode

    # ------------------------------------------------------------------
    # DASHBOARD
    # ------------------------------------------------------------------
    def _trigger_angel_cache_refresh(self):
        if not self.angel_client or not self.angel_client.is_connected or self._angel_fetch_in_progress:
            return
        if self._angel_cache_time > 0 and (time.time() - self._angel_cache_time < self._angel_cache_ttl):
            return

        def _worker():
            self._angel_fetch_in_progress = True
            try:
                rms = self.angel_client.get_rms_funds()
                self._cached_real_cash = float(rms.get("available_cash", self._cached_real_cash))
                self._cached_real_collateral = float(rms.get("collateral", self._cached_real_collateral))
                h = self.angel_client.get_all_holdings()
                self._cached_real_holdings_val = float(h.get("total_holding_value", 0.0))
                self._cached_real_inv_val = float(h.get("total_inv_value", 0.0))
                self._cached_real_holding_pnl = float(h.get("total_pnl", 0.0))
                self._cached_real_holding_pnl_pct = float(h.get("total_pnl_pct", 0.0))
                self._cached_holdings_list = h.get("holdings") or []
                self._cached_real_positions_list = self.angel_client.get_real_positions() or []
                self._cached_real_trades_list = self.angel_client.get_real_trades() or []
                self._angel_cache_time = time.time()
            except Exception as e:
                logger.debug(f"Angel cache refresh: {e}")
            finally:
                self._angel_fetch_in_progress = False

        threading.Thread(target=_worker, daemon=True).start()

    def get_dashboard_state(self) -> dict:
        now = datetime.now()
        is_market_hours = Config.SESSION_START_TIME <= now.time() <= Config.FORCE_EOD_SQUAREOFF
        is_holiday = bool(self.stream_ref and getattr(self.stream_ref, "is_market_closed", False))
        status = ("KILL_SWITCH_HALTED" if (self.kill_switch_active or self.ledger.global_halt) else
                  "PAUSED" if self.is_paused else
                  "MARKET_CLOSED" if (is_holiday or now.weekday() >= 5 or not is_market_hours) else "ACTIVE")
        unrealized = float(self.active_position.get("unrealized_pnl", 0.0)) if self.active_position else 0.0
        self._trigger_angel_cache_refresh()
        real_total = round(self._cached_real_cash + self._cached_real_holdings_val, 2)
        live = self.mode == "LIVE_TRADING"
        return {
            "status": status, "broker": self.broker, "trading_mode": self.mode,
            "strategy_mode": self.current_strategy_mode, "is_paused": self.is_paused,
            "kill_switch_active": self.kill_switch_active or self.ledger.global_halt,
            "total_capital": real_total if (live and real_total > 0) else self.total_capital,
            "free_margin": self._cached_real_cash if live else max(self.total_capital - self.margin_deployed, 0.0),
            "margin_deployed": self.margin_deployed,
            "real_cash": self._cached_real_cash, "real_collateral": self._cached_real_collateral,
            "real_holdings_val": self._cached_real_holdings_val, "real_total_capital": real_total,
            "holdings": self._cached_holdings_list, "total_inv_value": self._cached_real_inv_val,
            "total_holding_pnl": self._cached_real_holding_pnl, "total_holding_pnl_pct": self._cached_real_holding_pnl_pct,
            "real_positions": self._cached_real_positions_list,
            "margin_utilization_pct": round(self.margin_deployed / max(self.total_capital, 1.0) * 100, 1),
            "capital_buckets": {"options_sell": Config.CAPITAL_OPTIONS_SELL, "options_buy_cash": Config.CAPITAL_OPTIONS_BUY,
                                "stocks_mis": Config.CAPITAL_STOCKS_MIS},
            "daily_gross_pnl": round(self.daily_gross_pnl, 2), "daily_total_taxes": round(self.daily_total_taxes, 2),
            "daily_realized_pnl": round(self.daily_realized_pnl, 2),
            "bot_daily_net_pnl": round(self.ledger.daily_total, 2),
            "monthly_realized_pnl": round(self.monthly_realized_pnl, 2),
            "unrealized_pnl": round(unrealized, 2), "net_total_pnl": round(self.daily_realized_pnl + unrealized, 2),
            "max_daily_loss": Config.MAX_DAILY_LOSS_INR, "max_monthly_loss": Config.MAX_MONTHLY_LOSS_INR,
            "daily_loss_used_pct": round(min(max(-self.daily_realized_pnl, 0) / Config.MAX_DAILY_LOSS_INR * 100, 100), 1),
            "monthly_loss_used_pct": round(min(max(-self.monthly_realized_pnl, 0) / Config.MAX_MONTHLY_LOSS_INR * 100, 100), 1),
            "active_position": self.active_position, "trades_today": self.trades_today,
            "consecutive_losses": self.consecutive_losses,
            "trades_history": self._cached_real_trades_list if live else self.trades_history,
            "session_hours": "10:00 AM - 02:45 PM IST", "server_time": now.strftime("%H:%M:%S"),
        }
