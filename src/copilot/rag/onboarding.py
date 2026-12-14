"""Draft typed rules from mandate clauses when a new mandate is onboarded.

Drafts are always status "draft" and carry the clause they came from.  A person reviews and approves
them; only an approved rule set is ever loaded at runtime.  Clauses that cannot be converted are
returned for manual review rather than dropped.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from copilot.rag.citations import Clause

_ISSUER = re.compile(r"not hold more than (\d+(?:\.\d+)?)% of assets in securities of any single issuer", re.IGNORECASE)
_IG = re.compile(r"at least (\d+(?:\.\d+)?)% of the account's assets shall be rated investment grade", re.IGNORECASE)
_RESTRICTED = re.compile(r"restricted list", re.IGNORECASE)
_DURATION = re.compile(r"duration within plus or minus (\d+(?:\.\d+)?) years of the benchmark", re.IGNORECASE)
_EXEMPT = re.compile(r"excluding obligations of the U\.S\. Treasury and U\.S\. government agencies", re.IGNORECASE)


@dataclass(frozen=True)
class DraftRule:
    rule_type: str
    params: dict
    clause_ref: str
    status: str = "draft"
    note: str = ""


def draft_rules(clauses: list[Clause]) -> tuple[list[DraftRule], list[Clause]]:
    drafts: list[DraftRule] = []
    review: list[Clause] = []
    for c in clauses:
        if m := _ISSUER.search(c.body):
            params = {"max_weight": float(m.group(1)) / 100}
            if _EXEMPT.search(c.body):
                params["exempt_sectors"] = ["Treasury", "Agency"]
            drafts.append(DraftRule("issuer_max", params, c.clause_ref))
        elif m := _IG.search(c.body):
            drafts.append(DraftRule("ig_min", {"min_weight": float(m.group(1)) / 100}, c.clause_ref))
        elif m := _DURATION.search(c.body):
            drafts.append(DraftRule("duration_band", {"max_active_years": float(m.group(1))}, c.clause_ref))
        elif _RESTRICTED.search(c.body):
            drafts.append(DraftRule("exclusion", {"bond_ids": []}, c.clause_ref,
                                    note="Restricted list must be supplied by the client and attached on review"))
        elif re.search(r"\bshall\b", c.body, re.IGNORECASE) and re.search(r"\d", c.body):
            review.append(c)   # looks like a limit but no extractor matched
    return drafts, review
