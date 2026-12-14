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
    problem: Literal["direction", "unit", "missing", "bucket"]
    detail: str


_SHORTEN = re.compile(r"\b(shorten|reduce|cut|lower)\b[^.]*\bduration\b", re.IGNORECASE)
_LENGTHEN = re.compile(r"\b(lengthen|extend|increase|add)\b[^.]*\bduration\b", re.IGNORECASE)
_BPS = re.compile(r"(\d+(?:\.\d+)?)\s*(bps|bp|basis points)", re.IGNORECASE)

# Sector words a request may use, mapped to the sector names in a bucket.
_SECTOR_WORDS = {"energy": "Energy", "financials": "Financials", "financial": "Financials",
                 "industrials": "Industrials", "industrial": "Industrials", "utilities": "Utilities",
                 "utility": "Utilities", "technology": "Technology", "tech": "Technology",
                 "agency": "Agency", "agencies": "Agency"}
_SECTOR_ALT = "|".join(sorted(_SECTOR_WORDS, key=len, reverse=True))
_BAND = r"AAA|AA|A|BBB|BB|B"
# A bucket is a rating band next to a sector word, in either order ("BBB energy", "energy BBB").
# Bands are matched in capitals only, so the article "a" is never read as a rating.
_BUCKET = re.compile(rf"\b(?P<b1>{_BAND})\s+(?i:(?P<s1>{_SECTOR_ALT}))\b|\b(?i:(?P<s2>{_SECTOR_ALT}))\s+(?P<b2>{_BAND})\b")
_CUT = re.compile(r"\b(cut|trim|reduce|lower|decrease|underweight)\b", re.IGNORECASE)
_ADD = re.compile(r"\b(add|increase|raise|overweight)\b", re.IGNORECASE)


def _named_bucket(request: str) -> tuple[str | None, int]:
    """The bucket the request names ("Energy|BBB") and where it starts, or (None, -1)."""
    m = _BUCKET.search(request)
    if not m:
        return None, -1
    band = m.group("b1") or m.group("b2")
    word = (m.group("s1") or m.group("s2")).lower()
    return f"{_SECTOR_WORDS[word]}|{band}", m.start()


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
    issues += _bucket_issues(request, intent)
    return issues


def _bucket_issues(request: str, intent: Intent) -> list[SemanticIssue]:
    """The parse must name the same sector and rating band as the request, and change it in the
    direction the request's verb implies.  Trading the wrong bucket is a valid-but-wrong parse."""
    named, pos = _named_bucket(request)
    out: list[SemanticIssue] = []
    if named is None:
        if intent.bucket is not None:
            out.append(SemanticIssue(field="bucket", problem="bucket",
                                     detail=f"Parse names bucket {intent.bucket}, but the request names none"))
        return out
    if intent.bucket != named:
        out.append(SemanticIssue(field="bucket", problem="bucket",
                                 detail=f"Request names {named}; parse has {intent.bucket}"))
        return out
    # The verb governing this bucket is the last cut/add verb before it within the same clause.
    clause_start = max(request.rfind(sep, 0, pos) for sep in (",", ";", ".", " and ")) + 1
    lead = request[clause_start:pos]
    change = intent.bucket_active_change
    if _CUT.search(lead) and (change is None or change >= 0):
        out.append(SemanticIssue(field="bucket_active_change", problem="direction",
                                 detail=f"Request cuts {named} but parse change is {change}"))
    if _ADD.search(lead) and (change is None or change <= 0):
        out.append(SemanticIssue(field="bucket_active_change", problem="direction",
                                 detail=f"Request adds to {named} but parse change is {change}"))
    return out
