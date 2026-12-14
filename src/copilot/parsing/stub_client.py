"""Deterministic stand-in for the model, used in tests and the offline evaluation.

It parses common phrasings with regular expressions and can be scripted to fail on a route, so the
fallback and denial paths can be exercised without network access.  It is not a language model.
"""
from __future__ import annotations

import json
import re

from copilot.gateway.policy import Route

_NUM = r"(\d+(?:\.\d+)?)"
_WORDS = {"half a year": 0.5, "half": 0.5, "a quarter of a year": 0.25, "a year": 1.0, "one year": 1.0}


def rule_parse(request: str) -> dict:
    r = request.lower()
    out: dict = {}
    m = re.search(r"(shorten|reduce|cut|lower|lengthen|extend|increase) (?:the )?duration by " + _NUM, r)
    amount = float(m.group(2)) if m else next((v for k, v in _WORDS.items() if f"duration by {k}" in r), None)
    if amount is not None:
        verb = m.group(1) if m else re.search(r"(shorten|reduce|cut|lower|lengthen|extend|increase)", r).group(1)
        out["duration_change_years"] = -amount if verb in ("shorten", "reduce", "cut", "lower") else amount
    m = re.search(r"(cut|reduce|trim|add|increase) (?:our )?(bbb|bb|a|aa|aaa|b) (\w+) by " + _NUM, r)
    if m:
        sign = -1 if m.group(1) in ("cut", "reduce", "trim") else 1
        out["bucket"] = f"{m.group(3).capitalize()}|{m.group(2).upper()}"
        out["bucket_active_change"] = sign * float(m.group(4)) / 100
    m = re.search(r"turnover (?:under|below|at most|<) " + _NUM + "%", r)
    if m:
        out["max_turnover"] = float(m.group(1)) / 100
    m = re.search(r"tracking error (?:under|below|at most|<) " + _NUM + r"\s*(bps|bp|basis points)", r)
    if m:
        out["max_te_bps"] = float(m.group(1))
    return out


class StubClient:
    def __init__(self, fail_routes: set[Route] | None = None, wrong_routes: set[Route] | None = None,
                 scripted: dict[str, dict] | None = None) -> None:
        self.fail_routes = fail_routes or set()       # return unparseable text
        self.wrong_routes = wrong_routes or set()     # return a valid-but-wrong parse (sign flipped)
        self.scripted = scripted or {}                # exact request text -> JSON to return
        self.calls: list[Route] = []

    def complete(self, route: Route, system: str, user: str) -> tuple[str, str]:
        self.calls.append(route)
        model_id = f"stub-{route.value}"
        if route in self.fail_routes:
            return "Sorry, I could not do that.", model_id
        parsed = dict(self.scripted.get(user, rule_parse(user)))
        if route in self.wrong_routes and "duration_change_years" in parsed:
            parsed["duration_change_years"] = -parsed["duration_change_years"]
        return json.dumps(parsed), model_id
