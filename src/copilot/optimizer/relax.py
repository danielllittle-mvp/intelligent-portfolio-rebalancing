"""Bounded, tested relaxation for infeasible requests.

Mandate rules never move.  Only portfolio manager preferences are relaxed, one axis at a time, in a
fixed order (turnover, then tracking error).  Each candidate is found by bisection and confirmed by
re-solving, so the reported relaxation is known to work.  It is the smallest feasible value on that
axis to the stated step size, not a globally smallest change across all preferences.
"""
from __future__ import annotations

from dataclasses import dataclass, replace

from copilot.compliance.rules import RuleSet
from copilot.optimizer.solve import Problem, Targets, solve


@dataclass(frozen=True)
class Relaxation:
    axis: str                 # max_turnover | max_te_bps
    requested: float | None
    tested_value: float
    unit: str
    message: str


AXES = (("max_turnover", 1.0, 0.005, "decimal of NAV"), ("max_te_bps", 300.0, 1.0, "bps, annualized"))


def _feasible(p: Problem, t: Targets, rs: RuleSet) -> bool:
    # Conservative: an "optimal_inaccurate" status near the boundary does not count as feasible.
    return solve(p, t, rs).status == "optimal"


def find_relaxation(p: Problem, t: Targets, rs: RuleSet) -> Relaxation | None:
    for axis, upper, step, unit in AXES:
        requested = getattr(t, axis)
        if requested is None:
            continue
        if not _feasible(p, replace(t, **{axis: upper}), rs):
            continue          # relaxing this axis alone cannot help
        lo, hi = requested, upper
        while hi - lo > step:
            mid = (lo + hi) / 2
            if _feasible(p, replace(t, **{axis: mid}), rs):
                hi = mid
            else:
                lo = mid
        tested = round(hi / step) * step
        if tested < hi:
            tested += step
        if not _feasible(p, replace(t, **{axis: tested}), rs):   # confirm before reporting
            continue
        label = "one-way turnover" if axis == "max_turnover" else "tracking error"
        shown = f"{tested:.1%}" if axis == "max_turnover" else f"{tested:.0f} bps"
        asked = f"{requested:.1%}" if axis == "max_turnover" else f"{requested:.0f} bps"
        return Relaxation(axis, requested, tested, unit,
                          f"The request is not feasible with {label} at {asked}.  Raising {label} to {shown} "
                          "meets every other target with all mandate rules unchanged.")
    return None


def mandate_conflicts(p: Problem, t: Targets, rs: RuleSet) -> list[str]:
    """Explain a request that no preference relaxation can fix because it asks for something the
    mandate forbids.  Mandate rules are never relaxed; the portfolio manager is told which rule and
    clause stand in the way."""
    out: list[str] = []
    if t.duration_change is None:
        return out
    target = float(p.current @ p.durations) + t.duration_change
    bench = float(p.benchmark @ p.durations)
    for rule in rs.rules:
        if rule.rule_type == "duration_band":
            band = rule.params["max_active_years"]
            if abs(target - bench) - t.duration_tolerance > band:
                out.append(f"The requested duration of {target:.2f} years is {target - bench:+.2f} years from the "
                           f"benchmark's {bench:.2f}, outside the mandate band of +/- {band:.2f} years "
                           f"({rule.clause_ref}).  Mandate rules are not relaxed.")
    return out
