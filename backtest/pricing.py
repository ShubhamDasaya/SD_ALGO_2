"""
Black-Scholes option pricer with IV = India VIX x calibrated multiplier (by moneyness).
Calibrated against REAL NIFTY option 1-min candles (see calibrate()).
"""
import math
from datetime import datetime, time, date, timedelta

R = 0.065
# moneyness buckets in strike distance / spot (signed so that OTM > 0 for both CE and PE)
DEFAULT_K = {-0.02: 1.0, -0.01: 1.0, 0.0: 1.0, 0.005: 1.0, 0.01: 1.0, 0.015: 1.0, 0.02: 1.0, 0.03: 1.0}


def _ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs(spot, strike, t_years, iv, opt):
    if t_years <= 0 or iv <= 0:
        return max(spot - strike, 0) if opt == "CE" else max(strike - spot, 0)
    sq = iv * math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (R + iv * iv / 2) * t_years) / sq
    d2 = d1 - sq
    if opt == "CE":
        return spot * _ncdf(d1) - strike * math.exp(-R * t_years) * _ncdf(d2)
    return strike * math.exp(-R * t_years) * _ncdf(-d2) - spot * _ncdf(-d1)


def years_to_expiry(now: datetime, expiry: date) -> float:
    """Trading-time based: 375 market minutes per day, 252 days/yr, plus a small overnight weight."""
    exp_close = datetime.combine(expiry, time(15, 30))
    if now >= exp_close:
        return 0.0
    mins = 0.0
    d = now.date()
    cur = now
    while d <= expiry:
        o, c = datetime.combine(d, time(9, 15)), datetime.combine(d, time(15, 30))
        if d.weekday() < 5:
            s = max(cur, o)
            if c > s:
                mins += (c - s).total_seconds() / 60.0
            if d < expiry:
                mins += 60.0                      # overnight variance weight (~60 market-minutes)
        d += timedelta(days=1)
        cur = datetime.combine(d, time(0, 0))
    return mins / (375.0 * 252.0)


def _bucket(spot, strike, opt):
    m = (strike - spot) / spot if opt == "CE" else (spot - strike) / spot
    keys = sorted(DEFAULT_K)
    return min(keys, key=lambda k: abs(k - m))


class Pricer:
    def __init__(self, k_map=None):
        self.k = dict(k_map or DEFAULT_K)

    def price(self, spot, strike, opt, now, expiry, vix):
        t = years_to_expiry(now, expiry)
        iv = self.k[_bucket(spot, strike, opt)] * vix / 100.0
        return max(bs(spot, strike, t, iv, opt), 0.05)

    def calibrate(self, opt_candles: dict, spot_by_min: dict, vix_by_min: dict, expiry: date):
        """Fit the IV multiplier per moneyness bucket by grid search (min abs % error)."""
        samples = {k: [] for k in self.k}
        for (strike, opt), bars in opt_candles.items():
            for b in bars[::5]:
                ts = b["timestamp"]
                s, v = spot_by_min.get(ts), vix_by_min.get(ts)
                if not s or not v or b["close"] < 3:
                    continue
                samples[_bucket(s, strike, opt)].append((s, strike, opt, ts, v, b["close"]))
        report = {}
        for bk, rows in samples.items():
            if len(rows) < 30:
                continue
            best = None
            for k in [x / 100 for x in range(60, 181, 2)]:
                err = 0.0
                for s, st, o, ts, v, px in rows:
                    m = bs(s, st, years_to_expiry(ts, expiry), k * v / 100, o)
                    err += abs(m - px) / px
                err /= len(rows)
                if best is None or err < best[1]:
                    best = (k, err)
            self.k[bk] = best[0]
            report[bk] = (best[0], round(best[1] * 100, 1), len(rows))
        return report
