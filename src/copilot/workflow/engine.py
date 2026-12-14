"""The proposal workflow: one orchestrated, durable flow with a human approval gate.

Every state change is saved before the next step runs, so a worker that dies resumes from the last
committed step.  Inputs are pinned by ID and known-as-of time, so a resumed or replayed proposal uses
exactly the data it started with.  The engine proposes trades; it never sends orders.
"""
from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime, timedelta

import structlog

from copilot import config
from copilot.compliance.rules import RuleSetUnresolved, resolve_rule_set
from copilot.data.repository import NotEntitled, Repository
from copilot.optimizer.relax import Relaxation, SolverFailure, axis_name, find_relaxation, mandate_conflicts
from copilot.optimizer.relax import label as relax_label
from copilot.optimizer.solve import Problem
from copilot.parsing.intent import Intent
from copilot.parsing.llm_parse import PROMPT_VERSION, ModelClient, intent_to_targets, parse_request
from copilot.portfolio import UnvaluedPositions, reconcile, vectors
from copilot.rebalance import CASH_BUFFER, one_way_costs, rebalance
from copilot.report import narrative, structured_report
from copilot.risk import model as risk
from copilot.workflow.state import State, advance
from copilot.workflow.store import AuditLog, IdempotencyConflict, Proposal, request_fingerprint

log = structlog.get_logger()


# States a proposal can be left in mid-flow, from which processing continues without a new decision.
RESUMABLE = {State.REQUESTED, State.INPUTS_RESOLVED, State.APPROVED, State.OPTIMIZED, State.COMPLIANCE_CHECKED}


class Crash(Exception):
    """Raised by a test hook to simulate a worker dying between steps."""


@dataclass
class EngineConfig:
    snapshot_max_age_days: int = config.SNAPSHOT_MAX_AGE_DAYS
    narrative_client: ModelClient | None = None


class Engine:
    def __init__(self, repo: Repository, store, parser: ModelClient, audit: AuditLog,
                 cfg: EngineConfig | None = None, crash_after: Callable[[State], bool] | None = None) -> None:
        self.repo, self.store, self.parser, self.audit = repo, store, parser, audit
        self.cfg = cfg or EngineConfig()
        self.crash_after = crash_after or (lambda s: False)

    # ---- public API ---------------------------------------------------------------------------
    def submit(self, user_id: str, portfolio_id: str, request: str, idempotency_key: str | None,
               as_of: date, known_as_of: datetime) -> Proposal:
        if not self.repo.is_entitled(user_id, portfolio_id):
            self.audit.record(None, user_id, "denied", reason="not entitled", portfolio_id=portfolio_id)
            raise NotEntitled(f"{user_id} is not entitled to {portfolio_id}")
        key = idempotency_key or uuid.uuid4().hex
        fingerprint = request_fingerprint(portfolio_id, request, as_of.isoformat(), known_as_of.isoformat())
        try:
            # Keys are scoped to the caller; reusing one with a different request raises IdempotencyConflict.
            p, created = self.store.create_or_get(key, portfolio_id, user_id, request, fingerprint)
        except IdempotencyConflict:
            self.audit.record(None, user_id, "rejected", reason="idempotency key reused with a different request",
                              idempotency_key=key)
            raise
        if p.requested_by != user_id:          # defense in depth: the store is already scoped by user
            raise NotEntitled(f"{user_id} may not access {p.proposal_id}")
        if created:
            p.pinned_inputs = {"as_of": as_of.isoformat(), "known_as_of": known_as_of.isoformat()}
            p = self.store.save(p)
            self.audit.record(p.proposal_id, user_id, "requested", request=request, idempotency_key=key)
        return self.run(p.proposal_id)

    def approve(self, user_id: str, proposal_id: str) -> Proposal:
        p = self.get(user_id, proposal_id)
        if p.state != State.AWAITING_APPROVAL:
            return p                                  # idempotent: approving twice changes nothing
        p.state = advance(p.state, State.APPROVED)
        p = self.store.save(p)
        self.audit.record(p.proposal_id, user_id, "intent_approved")
        if self.crash_after(p.state):
            self.audit.record(p.proposal_id, user_id, "interrupted", after_state=p.state.value)
            raise Crash(f"simulated crash after {p.state.value}")
        return self.run(p.proposal_id)

    def get(self, user_id: str, proposal_id: str) -> Proposal:
        p = self.store.get(proposal_id)
        if p is None or p.requested_by != user_id:
            self.audit.record(proposal_id, user_id, "denied", reason="not proposal owner")
            raise NotEntitled(f"{user_id} may not access {proposal_id}")
        return p

    def retry(self, user_id: str, proposal_id: str) -> Proposal:
        p = self.get(user_id, proposal_id)
        if p.state == State.FAILED and p.retry_from:
            p.state, p.error, p.retry_from = advance(p.state, p.retry_from), None, None
            p = self.store.save(p)
            self.audit.record(p.proposal_id, user_id, "retried", resume_from=p.state.value)
        elif p.state in RESUMABLE:
            # Interrupted mid-flow (for example, after an approval was committed): continue from the
            # last committed step.  The approval is not repeated.
            self.audit.record(p.proposal_id, user_id, "resumed", resume_from=p.state.value, by="retry")
        return self.run(p.proposal_id)

    def resume_all(self) -> list[str]:
        """Worker entry point after a restart: continue every proposal that is mid-flow."""
        ids = self.store.resumable()
        for pid in ids:
            p = self.store.get(pid)
            self.audit.record(pid, p.requested_by, "resumed", resume_from=p.state.value, by="worker")
            self.run(pid)
        return ids

    # ---- the flow ----------------------------------------------------------------------------
    def run(self, proposal_id: str) -> Proposal:
        p = self.store.get(proposal_id)
        bound = log.bind(proposal_id=proposal_id)
        steps = {State.REQUESTED: self._resolve_inputs, State.INPUTS_RESOLVED: self._parse,
                 State.INTENT_PARSED: self._await_approval, State.APPROVED: self._optimize,
                 State.OPTIMIZED: self._comply}
        while p.state in steps:
            before = p.state
            p = steps[p.state](p)
            p = self.store.save(p)
            bound.info("step", from_state=before.value, to_state=p.state.value)
            if self.crash_after(p.state):
                self.audit.record(p.proposal_id, p.requested_by, "interrupted", after_state=p.state.value)
                raise Crash(f"simulated crash after {p.state.value}")
        return p

    def _snapshot(self, p: Proposal):
        pin = p.pinned_inputs
        return self.repo.snapshot(p.requested_by, p.portfolio_id, date.fromisoformat(pin["as_of"]),
                                  datetime.fromisoformat(pin["known_as_of"]))

    def _solver_failed(self, p: Proposal, status: str) -> Proposal:
        """The solver returned no answer.  That says nothing about whether the request is feasible, so
        the proposal fails recoverably (retry re-runs the optimization) instead of being blocked."""
        p.state, p.retry_from = advance(p.state, State.FAILED), State.APPROVED
        p.error = (f"The optimizer returned no solution (solver status {status!r}).  This is a solver failure, not "
                   "a finding that the request is infeasible; retry the proposal.")
        self.audit.record(p.proposal_id, p.requested_by, "failed", error=p.error, solver_status=status)
        return p

    @staticmethod
    def _validate_relaxation(snap, rs, targets, model, relax: Relaxation) -> Relaxation:
        """Re-run the full rebalance (rounding, final compliance, target checks) with the relaxed limit.
        Only a pass upgrades the claim from continuous feasibility to the rounded, compliant trade list."""
        res = rebalance(snap, rs, replace(targets, **{relax.axis: relax.tested_value}), model)
        name, shown = axis_name(relax.axis), relax_label(relax.axis, relax.tested_value)
        asked = relax_label(relax.axis, relax.requested)
        if res.status == "ready" and not res.warnings:
            return replace(relax, basis="rounded_and_compliant", message=(
                f"The request is not feasible with {name} at {asked}.  Raising {name} to {shown} meets every other "
                "target after lot rounding and the final compliance check, with all mandate rules unchanged."))
        issues = [b.message for b in res.breaches] + res.warnings
        detail = "; ".join(issues) if issues else f"the rebalance ended as {res.status}"
        return replace(relax, basis="continuous", message=(
            f"The request is not feasible with {name} at {asked}.  Raising {name} to {shown} makes the continuous "
            f"solution feasible with all mandate rules unchanged, but after lot rounding it does not pass: {detail}."))

    def _block(self, p: Proposal, reason: str, **detail) -> Proposal:
        p.state, p.error = advance(p.state, State.BLOCKED), reason
        p.result = {**p.result, "blocked_reason": reason, **detail}
        self.audit.record(p.proposal_id, p.requested_by, "blocked", reason=reason, **detail)
        return p

    def _resolve_inputs(self, p: Proposal) -> Proposal:
        snap = self._snapshot(p)
        as_of = date.fromisoformat(p.pinned_inputs["as_of"])
        if as_of - snap.snapshot_date > timedelta(days=self.cfg.snapshot_max_age_days):
            return self._block(p, f"Holdings snapshot {snap.snapshot_date} is older than "
                                  f"{self.cfg.snapshot_max_age_days} days")
        unvalued_held, unvalued_bench = reconcile(snap)
        if unvalued_held or unvalued_bench:
            # A position with no analytics would silently drop out of NAV, risk, and every mandate
            # percentage, so the proposal stops here rather than solving on a partial portfolio.
            return self._block(p, str(UnvaluedPositions(unvalued_held, unvalued_bench)),
                               unvalued_held=unvalued_held[:50], unvalued_benchmark=unvalued_bench[:50])
        missing = [b["bond_id"] for b in snap.bonds if b["bond_id"] in snap.par
                   and (b.get("eff_duration") is None or not b.get("rating"))]
        if missing:
            return self._block(p, "Held bonds are missing duration or rating", bonds=missing[:10])
        try:
            rs = resolve_rule_set(self.repo.rule_sets(p.requested_by, p.portfolio_id), p.portfolio_id, as_of)
        except RuleSetUnresolved as exc:
            return self._block(p, f"No approved rule set: {exc}")
        model = risk.build(snap.bonds)
        p.pinned_inputs = {**p.pinned_inputs, "snapshot_id": snap.snapshot_id,
                           "rule_set_id": rs.rule_set_id, "rule_set_version": rs.version,
                           "risk_model_id": model.model_id, "rate_factor_source": model.rate_source,
                           "rules": [asdict(r) for r in rs.rules]}
        p.state = advance(p.state, State.INPUTS_RESOLVED)
        self.audit.record(p.proposal_id, p.requested_by, "inputs_pinned", **p.pinned_inputs)
        return p

    def _parse(self, p: Proposal) -> Proposal:
        try:
            out = parse_request(p.request_text, self.parser)
        except Exception as exc:  # noqa: BLE001 - provider outage: recoverable, nothing half-written
            p.state, p.error, p.retry_from = advance(p.state, State.FAILED), f"Model call failed: {exc}", \
                State.INPUTS_RESOLVED
            self.audit.record(p.proposal_id, p.requested_by, "failed", error=p.error)
            return p
        for d in out.decisions:
            self.audit.record(p.proposal_id, p.requested_by, "routing_decision", allowed=d.allowed,
                              route=d.route.value if d.route else None, reason=d.reason)
        if out.status != "parsed":
            p.state, p.error, p.retry_from = advance(p.state, State.FAILED), out.message, State.INPUTS_RESOLVED
            p.result = {**p.result, "parse_status": out.status}
            self.audit.record(p.proposal_id, p.requested_by, "failed", error=out.message, status=out.status)
            return p
        p.intent = out.intent.model_dump()
        p.pinned_inputs = {**p.pinned_inputs, "parse_model": out.model_id, "parse_route": out.route,
                           "prompt_version": PROMPT_VERSION}
        p.state = advance(p.state, State.INTENT_PARSED)
        self.audit.record(p.proposal_id, p.requested_by, "intent_parsed", intent=p.intent, route=out.route)
        return p

    def _await_approval(self, p: Proposal) -> Proposal:
        p.state = advance(p.state, State.AWAITING_APPROVAL)
        return p

    def _optimize(self, p: Proposal) -> Proposal:
        snap = self._snapshot(p)
        rs = resolve_rule_set(self.repo.rule_sets(p.requested_by, p.portfolio_id), p.portfolio_id,
                              date.fromisoformat(p.pinned_inputs["as_of"]))
        if rs.rule_set_id != p.pinned_inputs["rule_set_id"]:
            return self._block(p, "Rule set changed after approval; resubmit for a new approval")
        model = risk.build(snap.bonds)
        targets = intent_to_targets(Intent(**p.intent))
        res = rebalance(snap, rs, targets, model)
        if res.status == "solver_error":
            return self._solver_failed(p, res.solver_status)
        if res.status == "infeasible":
            v = vectors(snap)
            problem = Problem(model.sigma, v.benchmark, v.current, v.durations, one_way_costs(v.bonds), v.bonds,
                              cash_buffer=CASH_BUFFER)
            conflicts = mandate_conflicts(problem, targets, rs)
            if conflicts:
                return self._block(p, "Not permitted by the mandate: " + "  ".join(conflicts), relaxation=None)
            try:
                relax = find_relaxation(problem, targets, rs)
            except SolverFailure as exc:
                return self._block(p, "Infeasible as requested.  The relaxation search stopped on a solver failure, "
                                      f"so no relaxation is offered ({exc})", relaxation=None)
            if relax is None:
                return self._block(p, "Infeasible as requested: no tested relaxation of turnover or tracking error "
                                      "meets the request with mandate rules unchanged", relaxation=None)
            relax = self._validate_relaxation(snap, rs, targets, model, relax)
            return self._block(p, "Infeasible as requested", relaxation=asdict(relax))
        rows = structured_report(res.before, res.after, snap.snapshot_id, res.turnover, res.estimated_cost_bps,
                                 len(res.trades), len(res.warnings))
        text, source = narrative(rows, None, self.cfg.narrative_client, blocked=bool(res.breaches))
        p.result = {**p.result, "status": res.status, "trades": [asdict(t) for t in res.trades],
                    "report": [asdict(r) for r in rows], "narrative": text, "narrative_source": source,
                    "breaches": [asdict(b) for b in res.breaches], "warnings": res.warnings,
                    "turnover_one_way": res.turnover, "rounding_drift": res.rounding_drift,
                    "cash_after": res.cash_after}
        p.state = advance(p.state, State.OPTIMIZED)
        self.audit.record(p.proposal_id, p.requested_by, "optimized", n_trades=len(res.trades),
                          turnover=res.turnover)
        return p

    def _comply(self, p: Proposal) -> Proposal:
        p.state = advance(p.state, State.COMPLIANCE_CHECKED)
        if p.result.get("breaches"):
            return self._block(p, "Rounded trade list breaches mandate rules")
        p.state = advance(p.state, State.READY)
        self.audit.record(p.proposal_id, p.requested_by, "ready")
        return p


def now_utc() -> datetime:
    return datetime.now(UTC)


__all__ = ["Crash", "Engine", "EngineConfig", "replace"]
