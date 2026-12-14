"""Deterministic mandate rules, evaluated on the rounded (tradable) portfolio.

Rules come from an approved, effective-dated rule set loaded by portfolio ID.  The runtime
never infers rules from search results; retrieval only supplies citations.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

import numpy as np


class RuleSetUnresolved(Exception):
    """No approved rule set applies on the as-of date; the proposal must be blocked."""


@dataclass(frozen=True)
class Rule:
    rule_id: str
    rule_type: str          # issuer_max | ig_min | exclusion | sector_max
    params: dict
    clause_ref: str


@dataclass(frozen=True)
class RuleSet:
    rule_set_id: str
    portfolio_id: str
    version: int
    effective_from: date
    effective_to: date
    status: str
    rules: tuple[Rule, ...] = field(default_factory=tuple)


def resolve_rule_set(candidates: list[RuleSet], portfolio_id: str, as_of: date) -> RuleSet:
    """Return the single approved rule set effective on as_of, or raise."""
    matches = [
        rs for rs in candidates
        if rs.portfolio_id == portfolio_id and rs.status == "approved"
        and rs.effective_from <= as_of < rs.effective_to
    ]
    if len(matches) != 1:
        raise RuleSetUnresolved(f"{len(matches)} approved rule sets apply to {portfolio_id} on {as_of}")
    return matches[0]


@dataclass(frozen=True)
class Breach:
    rule_id: str
    clause_ref: str
    message: str


def check(weights: np.ndarray, bonds: list[dict], rule_set: RuleSet, tol: float = 1e-9) -> list[Breach]:
    """Evaluate every rule; return all breaches (empty list means compliant)."""
    breaches: list[Breach] = []
    for rule in rule_set.rules:
        if rule.rule_type == "issuer_max":
            limit = rule.params["max_weight"]
            exempt = set(rule.params.get("exempt_sectors", []))
            totals: dict[str, float] = {}
            for w, b in zip(weights, bonds):
                if b["sector"] not in exempt:
                    totals[b["issuer_id"]] = totals.get(b["issuer_id"], 0.0) + float(w)
            for issuer, total in totals.items():
                if total > limit + tol:
                    breaches.append(Breach(rule.rule_id, rule.clause_ref,
                                           f"Issuer {issuer} at {total:.4%} exceeds {limit:.2%}"))
        elif rule.rule_type == "ig_min":
            ig = sum(float(w) for w, b in zip(weights, bonds) if b["is_ig"])
            if ig < rule.params["min_weight"] - tol:
                breaches.append(Breach(rule.rule_id, rule.clause_ref,
                                       f"Investment grade at {ig:.4%} below {rule.params['min_weight']:.2%}"))
        elif rule.rule_type == "exclusion":
            banned = set(rule.params["bond_ids"])
            for w, b in zip(weights, bonds):
                if b["bond_id"] in banned and w > tol:
                    breaches.append(Breach(rule.rule_id, rule.clause_ref, f"Excluded bond {b['bond_id']} held"))
        elif rule.rule_type == "sector_max":
            total = sum(float(w) for w, b in zip(weights, bonds) if b["sector"] == rule.params["sector"])
            if total > rule.params["max_weight"] + tol:
                breaches.append(Breach(rule.rule_id, rule.clause_ref,
                                       f"Sector {rule.params['sector']} at {total:.4%} exceeds {rule.params['max_weight']:.2%}"))
        else:
            raise ValueError(f"Unknown rule type {rule.rule_type}")
    return breaches
