"""
Backtest data loader (cached to data/bt_cache.pkl). Everything is REAL market data:
  * NIFTY / SENSEX spot 1-min, India VIX 1-min, NIFTY daily (PDH/PDL)
  * NIFTY futures 1-min (VWAP) + futures OI 5-min (institutional build-up)
  * NSE participant-wise OI (FII / DII / Pro / Client index futures & options), per day
  * Real NIFTY option 1-min candles for recent days (pricing-model calibration)
"""
import os
import csv
import io
import pickle
import logging
import urllib.request
from datetime import datetime, timedelta, time, date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(ROOT, "data", "bt_cache.pkl")
log = logging.getLogger("BTData")

NIFTY, VIX, SENSEX = "99926000", "99926017", "99919000"


def _oi(conn, exch, token, f, t, interval="FIVE_MINUTE"):
    try:
        conn._throttle("candle", 0.4)
        r = conn.smart_api.getOIData({"exchange": exch, "symboltoken": token, "interval": interval,
                                      "fromdate": f.strftime("%Y-%m-%d %H:%M"), "todate": t.strftime("%Y-%m-%d %H:%M")})
        return [(datetime.fromisoformat(x["time"]).replace(tzinfo=None), float(x["oi"])) for x in (r or {}).get("data") or []]
    except Exception as e:
        log.warning(f"OI {token}: {e}")
        return []


def fetch_participant_oi(d: date):
    url = f"https://nsearchives.nseindia.com/content/nsccl/fao_participant_oi_{d:%d%m%Y}.csv"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        raw = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "ignore")
    except Exception:
        return None
    rows = list(csv.reader(io.StringIO(raw)))
    hdr = [h.strip() for h in rows[1]]
    out = {}
    for r in rows[2:]:
        if r and r[0].strip() in ("Client", "DII", "FII", "Pro"):
            out[r[0].strip()] = {h: float(v) for h, v in zip(hdr[1:], r[1:]) if v.strip()}
    return out or None


def load(conn, instruments, start: datetime, end: datetime, refresh=False):
    if os.path.exists(CACHE) and not refresh:
        with open(CACHE, "rb") as f:
            d = pickle.load(f)
        if d.get("start") == start and d.get("end") == end:
            return d
    log.info("Downloading backtest data from Angel One / NSE ...")
    d = {"start": start, "end": end}
    d["nifty_1m"] = conn.get_candles("NSE", NIFTY, "ONE_MINUTE", start, end)
    d["vix_1m"] = conn.get_candles("NSE", VIX, "ONE_MINUTE", start, end)
    d["sensex_1m"] = conn.get_candles("BSE", SENSEX, "ONE_MINUTE", start, end)
    d["nifty_daily"] = conn.get_candles("NSE", NIFTY, "ONE_DAY", start - timedelta(days=40), end)
    d["sensex_daily"] = conn.get_candles("BSE", SENSEX, "ONE_DAY", start - timedelta(days=40), end)
    fut = instruments.nifty_future()
    d["fut"] = fut
    d["fut_1m"] = conn.get_candles("NFO", fut["token"], "ONE_MINUTE", start, end)
    d["fut_oi_5m"] = _oi(conn, "NFO", fut["token"], start, end)
    days = sorted({b["timestamp"].date() for b in d["nifty_1m"]})
    d["days"] = days
    # participant OI: file of day D is published after D's close -> bias for the NEXT day
    prev_days = [x["timestamp"].date() for x in d["nifty_daily"]]
    d["participant"] = {}
    for day in sorted(set(prev_days[-len(days) - 2:])):
        p = fetch_participant_oi(day)
        if p:
            d["participant"][day] = p
    # real option candles (calibration) for the nearest listed weekly, last ~6 sessions
    exp = instruments.nearest_expiry()
    cal_start = datetime.combine(days[-6], time(9, 15))
    spot_last = d["nifty_1m"][-1]["close"]
    atm = int(round(spot_last / 50) * 50)
    d["opt_cal"] = {"expiry": exp, "candles": {}}
    for k in range(atm - 400, atm + 401, 50):
        for t in ("CE", "PE"):
            c = instruments.get_option(k, t, exp)
            if c:
                d["opt_cal"]["candles"][(k, t)] = conn.get_candles("NFO", c["token"], "ONE_MINUTE", cal_start, end)
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    with open(CACHE, "wb") as f:
        pickle.dump(d, f)
    log.info(f"Cached: {len(days)} days, {len(d['nifty_1m'])} NIFTY bars, {len(d['fut_oi_5m'])} fut-OI pts, "
             f"{len(d['participant'])} participant files, {len(d['opt_cal']['candles'])} option series")
    return d


def _chunked(conn, exch, token, interval, start, end, days=28):
    out, s = [], start
    while s < end:
        e = min(s + timedelta(days=days), end)
        out += conn.get_candles(exch, token, interval, s, e)
        s = e + timedelta(minutes=1)
    seen, uniq = set(), []
    for b in out:
        if b["timestamp"] not in seen:
            seen.add(b["timestamp"]); uniq.append(b)
    return uniq


def load_long(conn, instruments, start: datetime, end: datetime, refresh=False):
    """~3 months: NIFTY / VIX / NIFTYBEES (volume -> VWAP proxy) 1-min + daily + participant OI."""
    path = os.path.join(ROOT, "data", f"bt_long_{start:%Y%m%d}_{end:%Y%m%d}.pkl")
    if os.path.exists(path) and not refresh:
        with open(path, "rb") as f:
            return pickle.load(f)
    bees = instruments.equity("NIFTYBEES")
    d = {"start": start, "end": end}
    d["nifty_1m"] = _chunked(conn, "NSE", NIFTY, "ONE_MINUTE", start, end)
    d["vix_1m"] = _chunked(conn, "NSE", VIX, "ONE_MINUTE", start, end)
    d["bees_1m"] = _chunked(conn, "NSE", bees["token"], "ONE_MINUTE", start, end)
    d["nifty_daily"] = conn.get_candles("NSE", NIFTY, "ONE_DAY", start - timedelta(days=40), end)
    d["fut_1m"], d["fut_oi_5m"], d["sensex_1m"], d["sensex_daily"] = [], [], [], []
    d["participant"] = {}
    for x in d["nifty_daily"]:
        if x["timestamp"] >= start - timedelta(days=7):
            p = fetch_participant_oi(x["timestamp"].date())
            if p:
                d["participant"][x["timestamp"].date()] = p
    with open(path, "wb") as f:
        pickle.dump(d, f)
    log.info(f"long cache: {len(d['nifty_1m'])} NIFTY, {len(d['bees_1m'])} BEES bars, {len(d['participant'])} participant files")
    return d
