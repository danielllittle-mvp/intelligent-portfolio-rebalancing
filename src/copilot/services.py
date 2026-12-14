"""Shared service layer used by both clients (web interface and MCP), so identity, entitlements, and
data boundaries are identical regardless of how a portfolio manager connects."""
from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime

from copilot.compliance.rules import resolve_rule_set
from copilot.workflow.engine import Engine
from copilot.workflow.store import Proposal


def proposal_view(p: Proposal, audit) -> dict:
    return {"proposal_id": p.proposal_id, "state": p.state.value, "portfolio_id": p.portfolio_id,
            "intent": p.intent, "error": p.error, "pinned_inputs": p.pinned_inputs, "result": p.result,
            "audit": audit.for_proposal(p.proposal_id)}


class CopilotService:
    def __init__(self, engine: Engine, citations=None, as_of: date | None = None,
                 known_as_of: datetime | None = None, governance=None) -> None:
        self.engine, self.citations = engine, citations
        self.as_of, self.known_as_of = as_of, known_as_of
        self.governance = governance

    def portfolio(self, user_id: str, portfolio_id: str) -> dict:
        snap = self.engine.repo.snapshot(user_id, portfolio_id, self.as_of, self.known_as_of)
        return {"portfolio_id": portfolio_id, "snapshot_id": snap.snapshot_id, "positions": len(snap.par)}

    def rule_set(self, user_id: str, portfolio_id: str) -> dict:
        rs = resolve_rule_set(self.engine.repo.rule_sets(user_id, portfolio_id), portfolio_id, self.as_of)
        rules = []
        for r in rs.rules:
            clause = self.citations.by_ref(portfolio_id, r.clause_ref) if self.citations else None
            rules.append({**asdict(r), "citation": clause.body if clause else None})
        return {"rule_set_id": rs.rule_set_id, "version": rs.version, "effective_from": str(rs.effective_from),
                "rules": rules}

    def propose(self, user_id: str, portfolio_id: str, request: str, idempotency_key: str) -> dict:
        p = self.engine.submit(user_id, portfolio_id, request, idempotency_key, self.as_of, self.known_as_of)
        return proposal_view(p, self.engine.audit)

    def approve(self, user_id: str, proposal_id: str) -> dict:
        return proposal_view(self.engine.approve(user_id, proposal_id), self.engine.audit)

    def get(self, user_id: str, proposal_id: str) -> dict:
        return proposal_view(self.engine.get(user_id, proposal_id), self.engine.audit)

    def retry(self, user_id: str, proposal_id: str) -> dict:
        return proposal_view(self.engine.retry(user_id, proposal_id), self.engine.audit)

    # ---- mandate governance (draft, complete, approve) -------------------------------------------
    def _gov(self):
        if self.governance is None:
            raise RuntimeError("Mandate governance is not configured")
        return self.governance

    def draft_rule_set(self, user_id: str, portfolio_id: str, effective_from: str) -> dict:
        g = self._gov()
        return g.view(g.draft(user_id, portfolio_id, date.fromisoformat(effective_from)))

    def get_rule_set_draft(self, user_id: str, rule_set_id: str) -> dict:
        g = self._gov()
        return g.view(g.get(user_id, rule_set_id))

    def edit_rule(self, user_id: str, rule_set_id: str, rule_id: str, params: dict) -> dict:
        g = self._gov()
        return g.view(g.set_params(user_id, rule_set_id, rule_id, params))

    def add_rule(self, user_id: str, rule_set_id: str, rule_type: str, params: dict, clause_ref: str) -> dict:
        g = self._gov()
        return g.view(g.add_rule(user_id, rule_set_id, rule_type, params, clause_ref))

    def dismiss_clause(self, user_id: str, rule_set_id: str, clause_ref: str, reason: str) -> dict:
        g = self._gov()
        return g.view(g.dismiss_clause(user_id, rule_set_id, clause_ref, reason))

    def approve_rule_set(self, user_id: str, rule_set_id: str) -> dict:
        g = self._gov()
        return g.view(g.approve(user_id, rule_set_id))

    def reject_rule_set(self, user_id: str, rule_set_id: str, reason: str) -> dict:
        g = self._gov()
        return g.view(g.reject(user_id, rule_set_id, reason))
