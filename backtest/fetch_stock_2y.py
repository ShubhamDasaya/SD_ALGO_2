"""
===============================================================================
FETCH 2-YEAR STOCK CANDLES (5-min + daily) FROM ANGEL ONE — resumable
===============================================================================
  python -m backtest.fetch_stock_2y --dry-run      # 3 stocks, check format + timing
  python -m backtest.fetch_stock_2y                # full F&O universe (skips finished)
  python -m backtest.fetch_stock_2y --symbols SBIN INFY

One file per stock: backtest/cache_2y/<token>.npz (compressed numpy arrays).
A stock is saved only after EVERY chunk succeeded, so a stopped run is simply
re-run: finished stocks are skipped, unfinished ones are fetched again.
Timestamps are stored as minutes since 1970-01-01 of the IST wall clock.
===============================================================================
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import date, datetime, timedelta
from typing import List, Optional, Tuple

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_DIR = os.path.join(ROOT, "backtest", "cache_2y")
EPOCH = datetime(1970, 1, 1)
DEFAULT_START, DEFAULT_END = date(2024, 11, 25), date(2026, 11, 27)   # = bt_long_20241125_20261127.pkl
DRY_RUN_SYMBOLS = ["HDFCBANK", "INFY", "TATASTEEL"]
FIVE_CHUNK_DAYS = 90       # Angel allows up to ~100 days per FIVE_MINUTE request
DAILY_CHUNK_DAYS = 365     # ONE_DAY allows far more; one year per request is safe
MAX_TRIES = 5


def to_min(ts: datetime) -> int:
    return int((ts - EPOCH).total_seconds() // 60)


def from_min(m: int) -> datetime:
    return EPOCH + timedelta(minutes=int(m))


def _fetch(conn, token: str, interval: str, d0: date, d1: date) -> Tuple[List[tuple], bool]:
    """One request with retry. Returns (rows, ok). ok=False only when every try failed."""
    params = {"exchange": "NSE", "symboltoken": str(token), "interval": interval,
              "fromdate": f"{d0:%Y-%m-%d} 09:00", "todate": f"{d1:%Y-%m-%d} 15:30"}
    for attempt in range(MAX_TRIES):
        conn._throttle("candle", 0.4)
        try:
            res = conn.smart_api.getCandleData(params)
        except Exception as e:                       # timeout / connection reset / 429 as exception
            msg = str(e)
            res = None
        else:
            msg = str((res or {}).get("message", ""))
        if res and res.get("status"):
            rows = []
            for r in res.get("data") or []:
                ts = datetime.fromisoformat(str(r[0])).replace(tzinfo=None)
                rows.append((to_min(ts), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])))
            return rows, True
        low = msg.lower()
        if "token" in low and ("invalid" in low or "expired" in low):
            conn.relogin()
        time.sleep(2.0 * (attempt + 1))
    print(f"      ✗ {interval} {d0}→{d1} failed after {MAX_TRIES} tries: {msg[:120]}")
    return [], False


def _chunks(d0: date, d1: date, size: int):
    cur = d0
    while cur <= d1:
        end = min(cur + timedelta(days=size - 1), d1)
        yield cur, end
        cur = end + timedelta(days=1)


def _arrays(rows: List[tuple], intraday: bool) -> dict:
    seen = {}
    for r in rows:
        if intraday:
            mod = r[0] % 1440
            if not (9 * 60 + 15 <= mod <= 15 * 60 + 25):
                continue
        seen[r[0]] = r
    rs = [seen[k] for k in sorted(seen)]
    a = np.array(rs, dtype=np.float64).reshape(-1, 6)
    return {"ts": a[:, 0].astype(np.int64), "o": a[:, 1], "h": a[:, 2], "l": a[:, 3], "c": a[:, 4], "v": a[:, 5]}


def fetch_symbol(conn, eq: dict, start: date, end: date) -> Optional[dict]:
    five_rows, daily_rows = [], []
    for a, b in _chunks(start - timedelta(days=40), end, DAILY_CHUNK_DAYS):   # 40d extra: PDH + 10-day avg
        rows, ok = _fetch(conn, eq["token"], "ONE_DAY", a, b)
        if not ok:
            return None
        daily_rows += rows
    for a, b in _chunks(start, end, FIVE_CHUNK_DAYS):
        rows, ok = _fetch(conn, eq["token"], "FIVE_MINUTE", a, b)
        if not ok:
            return None
        five_rows += rows
    d, f = _arrays(daily_rows, False), _arrays(five_rows, True)
    out = {f"d_{k}": v for k, v in d.items()}
    out.update({f"f_{k}": v for k, v in f.items()})
    out.update(symbol=np.array(eq["symbol"]), name=np.array(eq["name"]), token=np.array(eq["token"]),
               start=np.array(str(start)), end=np.array(str(end)))
    return out


def save(token: str, data: dict):
    tmp = os.path.join(CACHE_DIR, f"{token}.tmp.npz")
    np.savez_compressed(tmp, **data)
    os.replace(tmp, os.path.join(CACHE_DIR, f"{token}.npz"))


def main():
    ap = argparse.ArgumentParser(description="Fetch 2y 5m + daily candles for F&O stocks")
    ap.add_argument("--dry-run", action="store_true", help=f"only {', '.join(DRY_RUN_SYMBOLS)}")
    ap.add_argument("--symbols", nargs="*", help="NSE names, e.g. SBIN INFY")
    ap.add_argument("--start", type=date.fromisoformat, default=DEFAULT_START)
    ap.add_argument("--end", type=date.fromisoformat, default=DEFAULT_END)
    ap.add_argument("--refetch", action="store_true", help="ignore existing files")
    a = ap.parse_args()

    os.chdir(ROOT)
    sys.path.insert(0, ROOT)
    from angel_connector import get_shared_connector
    from instruments import InstrumentMaster

    os.makedirs(CACHE_DIR, exist_ok=True)
    gi = os.path.join(CACHE_DIR, ".gitignore")
    if not os.path.exists(gi):
        open(gi, "w").write("*\n")

    universe = InstrumentMaster().fno_stock_universe()
    want = DRY_RUN_SYMBOLS if a.dry_run else a.symbols
    if want:
        universe = [u for u in universe if u["name"] in want]
    todo = [u for u in universe
            if a.refetch or not os.path.exists(os.path.join(CACHE_DIR, f"{u['token']}.npz"))]
    print(f"Universe {len(universe)} stocks | already done {len(universe) - len(todo)} | to fetch {len(todo)} | "
          f"{a.start} → {a.end}")
    if not todo:
        return
    conn = get_shared_connector()
    if conn is None or conn.smart_api is None:
        print("✗ Angel One login failed — check config.env credentials.")
        return

    t0, failed = time.time(), []
    for n, eq in enumerate(todo, 1):
        ts = time.time()
        data = fetch_symbol(conn, eq, a.start, a.end)
        if data is None:
            failed.append(eq["name"])
            print(f"[{n}/{len(todo)}] {eq['name']:12} FAILED (will retry on next run)")
            continue
        save(eq["token"], data)
        el = time.time() - t0
        eta = el / n * (len(todo) - n)
        nf = len(data["f_ts"])
        first = from_min(data["f_ts"][0]) if nf else None
        last = from_min(data["f_ts"][-1]) if nf else None
        print(f"[{n}/{len(todo)}] {eq['name']:12} 5m bars {nf:6} ({first} → {last}) | daily {len(data['d_ts'])} | "
              f"{time.time() - ts:4.1f}s | ETA {eta / 60:5.1f} min", flush=True)
    print(f"\nDone in {(time.time() - t0) / 60:.1f} min. Failed: {failed or 'none'}")
    if a.dry_run:
        for eq in universe:
            p = os.path.join(CACHE_DIR, f"{eq['token']}.npz")
            if not os.path.exists(p):
                continue
            z = np.load(p)
            day = (z["f_ts"] // 1440)
            for want_day in (date(2026, 11, 25),):
                k = (datetime.combine(want_day, datetime.min.time()) - EPOCH).days
                idx = np.where(day == k)[0]
                if len(idx):
                    i = idx[0]
                    print(f"  check {eq['name']} {from_min(z['f_ts'][i])}: O {z['f_o'][i]} H {z['f_h'][i]} "
                          f"L {z['f_l'][i]} C {z['f_c'][i]} V {z['f_v'][i]:.0f} | bars that day {len(idx)}")


if __name__ == "__main__":
    main()
