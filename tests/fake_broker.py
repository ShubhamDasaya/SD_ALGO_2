"""
FAKE ANGEL ONE BROKER - lets the REAL live code path (angel_connector.place_order ->
wait_for_fill -> cancel -> final status, positions, quotes) run without money, and
misbehave on purpose: rejects, slow fills, partial fills, lost orders, network errors,
quote outages and unknown positions.

    broker = FakeSmartApi()
    conn = fake_connector(broker)               # a real AngelConnector wired to the fake
    broker.script = ["fill", "reject", ...]     # behaviour of the next orders, in order
"""
import itertools
from typing import Dict, List

import angel_connector


class FakeClock:
    """Replaces the time module inside angel_connector: sleeps are instant, time moves."""
    def __init__(self):
        self.t = 1_000_000.0

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeSmartApi:
    BEHAVIOURS = ("fill", "reject", "slow_fill", "never_fill", "partial", "lost", "net_error", "late_fill_after_cancel")

    def __init__(self):
        self.script: List[str] = []
        self.orders: Dict[str, dict] = {}
        self.positions: Dict[str, int] = {}          # tradingsymbol -> signed net qty
        self.ltp: Dict[str, float] = {}             # token -> price
        self.quotes_down = False
        self.extra_positions: List[dict] = []
        self.placed: List[dict] = []
        self._ids = itertools.count(1001)
        self.clock = None

    # --------------------------------------------------------------- helpers
    def _apply_fill(self, o, qty):
        sign = 1 if o["transactiontype"] == "BUY" else -1
        self.positions[o["tradingsymbol"]] = self.positions.get(o["tradingsymbol"], 0) + sign * qty
        o["filledshares"] = str(int(o.get("filledshares", "0")) + qty)

    # --------------------------------------------------------------- orders
    def placeOrderFullResponse(self, params):
        behaviour = self.script.pop(0) if self.script else "fill"
        self.placed.append(dict(params, behaviour=behaviour))
        if behaviour == "net_error":
            self._apply_fill_raw(params, behaviour)            # it DID reach the exchange
            raise ConnectionError("Read timed out")
        if behaviour == "reject":
            return {"status": False, "message": "RMS: margin exceeds", "data": None}
        oid = str(next(self._ids))
        price = self.ltp.get(str(params["symboltoken"]), 100.0)
        o = dict(params, orderid=oid, status="open", averageprice=price, filledshares="0",
                 behaviour=behaviour, polls=0, text="")
        self.orders[oid] = o
        qty = int(params["quantity"])
        if behaviour == "fill":
            o["status"] = "complete"; self._apply_fill(o, qty)
        elif behaviour == "partial":
            self._apply_fill(o, qty // 2)
        return {"status": True, "data": {"orderid": oid}}

    def _apply_fill_raw(self, params, behaviour):
        o = dict(params, filledshares="0")
        self._apply_fill(o, int(params["quantity"]))

    def orderBook(self):
        out = []
        for o in self.orders.values():
            o["polls"] += 1
            if o["behaviour"] == "slow_fill" and o["polls"] >= 3 and o["status"] == "open":
                o["status"] = "complete"; self._apply_fill(o, int(o["quantity"]))
            if o["behaviour"] == "lost":
                continue                                        # broker "forgot" it
            out.append({k: o[k] for k in ("orderid", "status", "averageprice", "filledshares", "text")})
        return {"status": True, "data": out}

    def cancelOrder(self, order_id, variety):
        o = self.orders.get(order_id)
        if not o:
            raise RuntimeError("order not found")
        if o["behaviour"] == "late_fill_after_cancel":
            o["status"] = "complete"; self._apply_fill(o, int(o["quantity"]))
            raise RuntimeError("cannot cancel: already complete")
        if o["status"] == "open":
            o["status"] = "cancelled"
        return {"status": True}

    # --------------------------------------------------------------- data
    def getMarketData(self, mode, exchangeTokens):
        if self.quotes_down:
            raise ConnectionError("quote service down")
        fetched = [{"symbolToken": t, "ltp": self.ltp[t], "avgPrice": self.ltp[t], "tradeVolume": 1_000_000,
                    "percentChange": 1.0, "opnInterest": 0}
                   for toks in exchangeTokens.values() for t in toks if t in self.ltp]
        return {"status": True, "data": {"fetched": fetched}}

    def ltpData(self, exch, sym, tok):
        return {"status": True, "data": {"ltp": self.ltp.get(str(tok), 0)}}

    def position(self):
        rows = [{"tradingsymbol": s, "netqty": str(q), "producttype": "INTRADAY"} for s, q in self.positions.items() if q]
        return {"status": True, "data": rows + self.extra_positions}

    def getMarginApi(self, params):
        return {"status": True, "data": {"totalMarginRequired": 30000}}

    def rmsLimit(self):
        return {"status": True, "data": {"availablecash": "15000", "collateral": "50000", "net": "65000"}}


def fake_connector(broker: FakeSmartApi) -> angel_connector.AngelConnector:
    clock = FakeClock()
    angel_connector.time = clock                 # instant sleeps inside the real connector code
    angel_connector._LAST_CALL.clear()
    c = angel_connector.AngelConnector("FAKE", "FAKE", "0", "FAKE")
    c.smart_api, c.is_connected = broker, True
    broker.clock = clock
    return c
