"""Typed intent and semantic checks.

Schema validation catches malformed output; semantic checks catch valid-but-wrong parses such as a
reversed direction or a misread unit, by comparing the parse with cues in the original request.
"""
from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field


class Intent(BaseModel):
    duration_change_years: float | None = Field(None, ge=-3.0, le=3.0)
    bucket: str | None = Field(None, pattern=r"^[A-Za-z ]+\|(AAA|AA|A|BBB|BB|B|CCC)$")
    bucket_active_change: float | None = Field(None, ge=-0.20, le=0.20)   # decimal
    max_turnover: float | None = Field(None, gt=0, le=1.0)               # decimal
    max_te_bps: float | None = Field(None, gt=0, le=500)                 # annualized bps
    unparsed: list[str] = Field(default_factory=list)                    # phrases the model could not map


class SemanticIssue(BaseModel):
    field: str
    problem: Literal["direction", "unit", "missing"]
    detail: str


_SHORTEN = re.compile(r"\b(shorten|reduce|cut|lower)\b[^.]*\bduration\b", re.IGNORECASE)
_LENGTHEN = re.compile(r"\b(lengthen|extend|increase|add)\b[^.]*\bduration\b", re.IGNORECASE)
_BPS = re.compile(r"(\d+(?:\.\d+)?)\s*(bps|bp|basis points)", re.IGNORECASE)


def semantic_check(request: str, intent: Intent) -> list[SemanticIssue]:
    issues: list[SemanticIssue] = []
    d = intent.duration_change_years
    if _SHORTEN.search(request) and (d is None or d >= 0):
        issues.append(SemanticIssue(field="duration_change_years", problem="direction",
                                    detail="Request shortens duration but parse is not negative"))
    if _LENGTHEN.search(request) and (d is None or d <= 0):
        issues.append(SemanticIssue(field="duration_change_years", problem="direction",
                                    detail="Request lengthens duration but parse is not positive"))
    m = _BPS.search(request)
    if m and "tracking" in request.lower():
        stated = float(m.group(1))
        if intent.max_te_bps is None or abs(intent.max_te_bps - stated) > 1e-6:
            issues.append(SemanticIssue(field="max_te_bps", problem="unit",
                                        detail=f"Request states {stated} bps; parse has {intent.max_te_bps}"))
    return issues
