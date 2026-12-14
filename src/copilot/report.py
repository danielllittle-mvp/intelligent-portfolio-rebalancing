"""Structured before-and-after report, and a narrative that is checked against it.

The table is rendered straight from solver output, with a metric, unit, and snapshot ID on every
row.  The narrative may only restate figures that appear in the table; the validator rejects any
narrative containing a number it cannot match, and the template narrative is used instead.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import structlog

from copilot.gateway.policy import DataClass, Route, decide

log = structlog.get_logger()

ROWS = (
    ("duration_years", "Duration", "years", 2),
    ("active_duration_years", "Active duration", "years", 2),
    ("tracking_error_bps", "Tracking error (annualized)", "bps", 1),
    ("active_krd_2y_years", "Active key rate duration, 2y", "years", 2),
    ("active_krd_5y_years", "Active key rate duration, 5y", "years", 2),
    ("active_krd_10y_years", "Active key rate duration, 10y", "years", 2),
    ("active_krd_30y_years", "Active key rate duration, 30y", "years", 2),
    ("active_dts_Energy_years_x_bps", "Active DTS, Energy", "years x bps", 1),
)


@dataclass(frozen=True)
class Row:
    metric: str
    unit: str
    before: float
    after: float
    snapshot_id: str


def structured_report(before: dict, after: dict, snapshot_id: str, turnover: float, cost_bps: float,
                      n_trades: int, n_warnings: int = 0) -> list[Row]:
    rows = [Row(label, unit, round(before[key], dp), round(after[key], dp), snapshot_id)
            for key, label, unit, dp in ROWS]
    rows += [Row("One-way turnover", "% of NAV", 0.0, round(100 * turnover, 2), snapshot_id),
             Row("Estimated transaction cost", "bps of NAV", 0.0, round(cost_bps, 1), snapshot_id),
             Row("Number of trades", "count", 0, n_trades, snapshot_id),
             Row("Requested targets missed after rounding", "count", 0, n_warnings, snapshot_id)]
    return rows


def template_narrative(rows: list[Row], binding: str | None, blocked: bool = False) -> str:
    r = {row.metric: row for row in rows}
    te, dur = r["Tracking error (annualized)"], r["Duration"]
    lead = ("Blocked: not tradable as proposed.  The rounded trade list would have moved"
            if blocked else "The proposal moves")
    text = (f"{lead} duration from {dur.before:.2f} to {dur.after:.2f} years and tracking error "
            f"from {te.before:.1f} to {te.after:.1f} bps, with one-way turnover of "
            f"{r['One-way turnover'].after:.2f}% of NAV across {int(r['Number of trades'].after)} trades.")
    missed = int(r["Requested targets missed after rounding"].after)
    if missed:
        text += f"  {missed} requested target(s) fall outside tolerance after lot rounding; see the warnings."
    if binding:
        text += f"  The binding constraint was {binding}."
    return text


_NUM = re.compile(r"-?\d+(?:\.\d+)?")


def validate_narrative(text: str, rows: list[Row], tol: float = 0.051) -> list[str]:
    """Return the numbers in the narrative that do not match any table value (empty list = valid)."""
    allowed = {v for row in rows for v in (row.before, row.after)}
    allowed |= {round(abs(row.after - row.before), 2) for row in rows}
    unmatched = []
    for token in _NUM.findall(text.replace(",", "")):
        x = float(token)
        if not any(abs(x - a) <= tol for a in allowed):
            unmatched.append(token)
    return unmatched


def narrative(rows: list[Row], binding: str | None, client=None, blocked: bool = False) -> tuple[str, str]:
    """Return (text, source).  The model sees only derived metrics, so the external route is permitted.
    A blocked trade list always gets the template, so no generated text can present it as a proposal."""
    fallback = template_narrative(rows, binding, blocked)
    if client is None or blocked:
        return fallback, "template"
    table = "\n".join(f"{row.metric} ({row.unit}): {row.before} -> {row.after}" for row in rows)
    for attempt in range(2):
        decision = decide(DataClass.DERIVED, attempt)
        if not decision.allowed:
            break
        try:
            text, _ = client.complete(decision.route,
                                      "Write two short sentences for a portfolio manager summarizing this "
                                      "rebalance.  Use only numbers that appear in the table.", table)
        except Exception as exc:  # noqa: BLE001 - any provider failure falls back to the template
            log.warning("narrative_model_failed", route=decision.route.value, error=str(exc))
            continue
        if text and not validate_narrative(text, rows):
            return text, f"model:{decision.route.value}"
    return fallback, "template"


__all__ = ["Route", "Row", "narrative", "structured_report", "template_narrative", "validate_narrative"]
