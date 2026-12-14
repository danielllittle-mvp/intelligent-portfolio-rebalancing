"""Turn a portfolio manager's words into a typed intent, through the policy-checked gateway.

Flow: classify the payload -> policy decision -> model call -> schema validation -> semantic checks.
A schema or semantic failure may fall back to the next permitted route; if policy forbids the next
route, the outcome is "denied" with a clear message, and nothing is sent externally.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Protocol

from pydantic import ValidationError

from copilot import config
from copilot.gateway.policy import DataClass, Decision, Route, decide
from copilot.optimizer.solve import Targets
from copilot.parsing.intent import Intent, SemanticIssue, semantic_check

PROMPT_VERSION = "intent-v2"

SYSTEM_PROMPT = """You convert a fixed income portfolio manager's rebalancing request into JSON.
Return only a JSON object matching this schema: {schema}
Rules:
- duration_change_years is negative to shorten duration and positive to lengthen it, in years.
- bucket is "<Sector>|<RatingBand>", for example "Energy|BBB".
- bucket_active_change and max_turnover are decimals: 2 points or 2% is 0.02.  Turnover is one-way.
- max_te_bps is annualized tracking error in basis points: "75 bps" is 75.
- Put any phrase you cannot map into "unparsed".  Never invent a constraint."""

_HOLDINGS_CUES = re.compile(r"\bSYN\d{5}\b|\$\s?\d[\d,]*(\.\d+)?\s?(mm|m|k)?\b|\bpar\b", re.IGNORECASE)
_CUSIP = re.compile(r"\b[0-9]{3}[0-9A-Z]{5}[0-9]\b")   # case-sensitive: 9 characters, digits at both ends


def classify_payload(request: str, context: dict | None = None) -> DataClass:
    """HOLDINGS if the request or context carries positions or identifiers; otherwise DERIVED."""
    if context and context.get("holdings"):
        return DataClass.HOLDINGS
    if _HOLDINGS_CUES.search(request) or _CUSIP.search(request):
        return DataClass.HOLDINGS
    return DataClass.DERIVED


class ModelClient(Protocol):
    def complete(self, route: Route, system: str, user: str) -> tuple[str, str]:
        """Return (text, model_id)."""
        ...


class LiteLLMClient:
    """Production client: local route through Ollama, external route through Amazon Bedrock."""

    def complete(self, route: Route, system: str, user: str) -> tuple[str, str]:
        import litellm
        model = config.LOCAL_MODEL if route == Route.LOCAL else config.EXTERNAL_MODEL
        if not model:
            raise RuntimeError("EXTERNAL_MODEL is not set; the external route is unavailable")
        kwargs = {"api_base": config.LOCAL_MODEL_URL} if route == Route.LOCAL else {}
        resp = litellm.completion(model=model, temperature=0, timeout=30,
                                  messages=[{"role": "system", "content": system},
                                            {"role": "user", "content": user}], **kwargs)
        return resp.choices[0].message.content, model


@dataclass
class ParseOutcome:
    status: str                                  # parsed | denied | failed
    intent: Intent | None = None
    route: str | None = None
    model_id: str | None = None
    data_class: str = ""
    decisions: list[Decision] = field(default_factory=list)
    issues: list[SemanticIssue] = field(default_factory=list)
    message: str = ""


def _extract_json(text: str) -> dict:
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise ValueError("no JSON object in model output")
    return json.loads(match.group(0))


def parse_request(request: str, client: ModelClient, context: dict | None = None) -> ParseOutcome:
    data_class = classify_payload(request, context)
    system = SYSTEM_PROMPT.format(schema=json.dumps(Intent.model_json_schema()))
    outcome = ParseOutcome(status="failed", data_class=data_class.value)
    for attempt in range(2):
        decision = decide(data_class, attempt)
        outcome.decisions.append(decision)
        if not decision.allowed:
            outcome.status, outcome.message = "denied", decision.reason
            return outcome
        try:
            text, model_id = client.complete(decision.route, system, request)
            intent = Intent.model_validate(_extract_json(text))
        except (ValueError, ValidationError, json.JSONDecodeError) as exc:
            outcome.message = f"{decision.route.value} output rejected: {exc}"
            continue
        issues = semantic_check(request, intent)
        if issues:
            outcome.issues, outcome.message = issues, f"{decision.route.value} parse failed semantic checks"
            continue
        outcome.status, outcome.intent = "parsed", intent
        outcome.route, outcome.model_id, outcome.message = decision.route.value, model_id, "ok"
        return outcome
    return outcome


def intent_to_targets(intent: Intent) -> Targets:
    return Targets(duration_change=intent.duration_change_years, bucket=intent.bucket,
                   bucket_active_change=intent.bucket_active_change, max_turnover=intent.max_turnover,
                   max_te_bps=intent.max_te_bps)
