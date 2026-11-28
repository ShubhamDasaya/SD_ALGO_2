"""
===============================================================================
PROFIT LADDER - "once a trade has been in profit, don't let it become a big loss"
===============================================================================
One rule for all engines. Profit and stops are measured in R (R = the money at risk
at entry). Steps are (trigger_R, lock_R): when the BEST profit seen reaches trigger_R,
the stop moves to lock_R (negative = smaller loss, 0 = break-even incl. charges,
positive = locked profit). After the last step the stop trails `trail_R` below the peak.
The stop only ever moves in the trade's favour.

Example with R = ₹600 and steps ((0.5,-0.5),(1,0),(2,1),(4,3.5)), trail 0.5:
    peak +₹300  -> stop at -₹300          peak +₹600  -> stop at break-even
    peak +₹1,200 -> stop at +₹600          peak +₹2,400 -> stop at +₹2,100
    peak +₹3,000 -> stop at +₹2,700 (trailing 0.5R)
A trade that never goes into profit still exits at its initial stop (-1R):
a ladder protects profits, it cannot stop a trade that goes wrong from the start.
===============================================================================
"""
from typing import Optional, Sequence, Tuple

Steps = Sequence[Tuple[float, float]]


def ladder_lock(peak_r: float, steps: Steps, trail_r: float = 0.0) -> Optional[float]:
    """Stop level in R for a given peak profit in R (None = keep the initial stop)."""
    lock = None
    for trigger, level in steps:
        if peak_r >= trigger:
            lock = level if lock is None else max(lock, level)
    if trail_r and steps and peak_r >= steps[-1][0]:
        lock = max(lock if lock is not None else -1.0, peak_r - trail_r)
    return lock


def ladder_stop_price(entry: float, risk_per_unit: float, peak_price: float, is_long: bool,
                      steps: Steps, trail_r: float, be_cost_per_unit: float = 0.0) -> Optional[float]:
    """
    Price-space version. is_long=True for bought options and long stocks (stop below),
    False for short stocks (stop above). Break-even (lock 0) adds the round-trip charges
    per unit so a "break-even" exit really costs nothing.
    """
    if risk_per_unit <= 0:
        return None
    sign = 1 if is_long else -1
    peak_r = sign * (peak_price - entry) / risk_per_unit
    lock = ladder_lock(peak_r, steps, trail_r)
    if lock is None:
        return None
    extra = be_cost_per_unit if lock >= 0 else 0.0
    return entry + sign * (lock * risk_per_unit + extra)
