"""Seeded scenarios shared by the tests and the evaluation harness."""
from __future__ import annotations

import dataclasses
from datetime import UTC, datetime

from copilot.compliance.rules import Rule
from copilot.data.seed import Seed

DEMO_REQUEST = "Shorten duration by 0.5 years, cut BBB energy by 2 points, and keep tracking error under 75 bps"
INFEASIBLE_REQUEST = "Shorten duration by 1.0 years and keep turnover under 3%"
LATE_CORRECTION_AT = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)


def rounding_breach(seed: Seed) -> Seed:
    """The pinned issuer's bonds trade in $1,000,000 lots and the client has tightened its issuer cap
    to 2.9%.  The continuous solution sells down to the cap; rounding to whole lots does not."""
    issuer = seed.portfolios["P1"]["pinned_issuer"]
    for b in seed.bonds:
        if b["issuer_id"] == issuer:
            b["lot_size"] = 1_000_000
    tightened = []
    for rs in seed.rule_sets:
        if rs.portfolio_id == "P1" and rs.version == 1:
            rules = tuple(dataclasses.replace(r, params={**r.params, "max_weight": 0.029})
                          if r.rule_type == "issuer_max" else r for r in rs.rules)
            rs = dataclasses.replace(rs, rules=rules)
        tightened.append(rs)
    seed.rule_sets = tightened
    # The client's amended clause says the same thing as the tightened rule, so the citation shown
    # beside the rule matches the limit being enforced.
    for m in seed.mandates:
        if m["portfolio_id"] == "P1" and m["clause_ref"] == "IPS 4.2":
            m["body"] = m["body"].replace("more than 3% of assets", "more than 2.9% of assets")
    return seed


def without_rule_sets(seed: Seed, portfolio_id: str = "P1") -> Seed:
    seed.rule_sets = [rs for rs in seed.rule_sets if rs.portfolio_id != portfolio_id]
    return seed


def late_rating_correction(seed: Seed) -> dict:
    """Downgrade P1's largest BBB energy holding to BB, recorded after the fact.  The bond leaves the
    BBB energy bucket the demo request trims, so a run that knows about the correction trades differently."""
    held = {r["bond_id"]: r["par_amount"] for r in seed.holdings_rows if r["portfolio_id"] == "P1"}
    sector = {b["bond_id"]: b["sector"] for b in seed.bonds}
    energy_bbb = [r for r in seed.analytics_rows
                  if r["bond_id"] in held and sector[r["bond_id"]] == "Energy" and r["rating"] == "BBB"]
    target = max(energy_bbb, key=lambda r: held[r["bond_id"]])
    row = {**target, "recorded_at": LATE_CORRECTION_AT, "rating": "BB", "is_ig": False}
    seed.analytics_rows.append(row)
    return row


TREASURY_CAP = 0.245


def sector_cap(seed: Seed) -> Seed:
    """The client caps U.S. Treasuries at 24.5% of NAV (IPS 4.4).  P1 holds about 24.1%, and the
    demonstration request would otherwise shorten duration mainly by buying short Treasuries, taking
    them to about 25.6%.  With the cap in the optimizer the request is met another way; without it,
    the continuous solution breaches the cap and the proposal would be blocked at the final check."""
    capped = []
    for rs in seed.rule_sets:
        if rs.portfolio_id == "P1" and rs.version == 1:
            cap = Rule("P1-v1-R5", "sector_max", {"sector": "Treasury", "max_weight": TREASURY_CAP},
                       "IPS 4.4")
            rs = dataclasses.replace(rs, rules=(*rs.rules, cap))
        capped.append(rs)
    seed.rule_sets = capped
    seed.mandates = [*seed.mandates, {"portfolio_id": "P1", "clause_ref": "IPS 4.4",
                                      "body": "Obligations of the U.S. Treasury shall not exceed 24.5% of the "
                                              "Account's assets."}]
    return seed


def unvalued_holding(seed: Seed, portfolio_id: str = "P1") -> str:
    """Remove every analytics record for P1's largest non-Treasury holding, so the position is held
    but cannot be valued.  Returns the bond ID."""
    held = {}
    for r in seed.holdings_rows:
        if r["portfolio_id"] == portfolio_id:
            held[r["bond_id"]] = held.get(r["bond_id"], 0.0) + r["par_amount"]
    sectors = {b["bond_id"]: b["sector"] for b in seed.bonds}
    bond_id = max((b for b in held if sectors[b] != "Treasury"), key=held.get)
    seed.analytics_rows = [r for r in seed.analytics_rows if r["bond_id"] != bond_id]
    return bond_id


# Scenarios that can be loaded for a live demonstration, by name:
#   database: python -m copilot.data.seed --scenario rounding_breach
#   local:    COPILOT_SCENARIO=rounding_breach uvicorn copilot.web.app:app
DEMO_SCENARIOS = {
    "rounding_breach": "P1's issuer cap tightened to 2.9% and the pinned issuer traded in $1,000,000 lots; "
                       "the demonstration request is blocked after lot rounding",
    "sector_cap": "IPS 4.4 caps Treasuries at 24.5%; the demonstration request is met by different trades",
    "unvalued_holding": "P1's largest non-Treasury holding has no analytics; every P1 proposal is blocked",
}


def apply_scenario(seed: Seed, name: str) -> Seed:
    if name == "rounding_breach":
        return rounding_breach(seed)
    if name == "sector_cap":
        return sector_cap(seed)
    if name == "unvalued_holding":
        unvalued_holding(seed)
        return seed
    raise ValueError(f"Unknown scenario {name!r}; choose one of: {', '.join(DEMO_SCENARIOS)}")
