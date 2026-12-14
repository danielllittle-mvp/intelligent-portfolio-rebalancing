"""Mandate governance: a drafted rule set is completed, then approved by a second person, before it can
govern any proposal.

Lifecycle
---------
1. Draft.  Rules are drafted from the portfolio's mandate clauses (copilot.rag.onboarding).  Every
   clause that no drafted rule implements is open: the extractors cover only some limit types, so a
   clause such as "Derivatives are prohibited" must be decided by a person, never skipped.  A
   portfolio manager entitled to the portfolio, or a mandate reviewer, may draft.
2. Complete.  The creator or a reviewer fills in what the text cannot supply (for example the
   client's restricted list), adds a rule for an open clause, or dismisses it with a recorded reason
   (for example, a statement of objective, or a restriction enforced outside the optimizer).
   Drafts never reach the runtime: only approved rule sets are resolved.
3. Approve or reject.  Only a mandate reviewer for the portfolio may decide, and never the person
   who created the draft (four-eyes).  Approval is checked against the portfolio's mandate as it
   stands at that moment: every clause must have a recorded disposition (implemented by a rule, or
   dismissed with a reason), every rule must cite a clause that exists in that mandate, and every
   rule must be complete.  Approval may not be retroactive.  On approval the version in force on the
   new start date is closed on that date, and the new version ends where any later approved version
   begins, so exactly one approved rule set applies on every date.

The database enforces four-eyes approval and rule immutability independently (migration 006), so
the controls hold even if this service were bypassed.  AI agents connected through MCP may draft
and inspect rule sets but have no tool to approve them.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, date, datetime

from copilot.compliance.rules import RULE_TYPES, Rule, RuleSet, validate_rule
from copilot.data.repository import NotEntitled
from copilot.rag.citations import Clause
from copilot.rag.onboarding import draft_rules

FAR_FUTURE = date(9999, 12, 31)


class GovernanceError(Exception):
    """A governance control refused the action (the message says which and why)."""


@dataclass(frozen=True)
class RuleSetRecord:
    rule_set: RuleSet
    created_by: str
    created_at: datetime
    approved_by: str | None = None
    approved_at: datetime | None = None
    open_clauses: tuple[str, ...] = ()
    decision_note: str | None = None
    dismissed: tuple[tuple[str, str, str], ...] = ()   # (clause_ref, reason, user_id)

    def view(self, problems: list[str] | None = None) -> dict:
        rs = self.rule_set
        return {"rule_set_id": rs.rule_set_id, "portfolio_id": rs.portfolio_id, "version": rs.version,
                "status": rs.status, "effective_from": str(rs.effective_from), "effective_to": str(rs.effective_to),
                "rules": [asdict(r) for r in rs.rules], "open_clauses": list(self.open_clauses),
                "created_by": self.created_by, "created_at": str(self.created_at),
                "approved_by": self.approved_by, "approved_at": str(self.approved_at) if self.approved_at else None,
                "decision_note": self.decision_note,
                "dismissed_clauses": [{"clause_ref": c, "reason": r, "by": u} for c, r, u in self.dismissed],
                "problems": problems if problems is not None else []}


def approval_problems(rec: RuleSetRecord, mandate: list[Clause]) -> list[str]:
    """Everything that stops this draft from being approved (empty list means it is ready).

    mandate is the portfolio's clause list at the time of the check, so a clause added after the
    draft was created is caught too."""
    out = []
    refs = [c.clause_ref for c in mandate]
    if not mandate:
        out.append("The portfolio has no mandate clauses on record; nothing can be approved against it")
    if not rec.rule_set.rules:
        out.append("The rule set has no rules")
    implemented = {r.clause_ref for r in rec.rule_set.rules}
    dismissed = {c for c, _, _ in rec.dismissed}
    undecided = [ref for ref in refs if ref not in implemented and ref not in dismissed]
    if undecided:
        out.append(f"Clauses with no recorded disposition: {', '.join(undecided)} (add a rule that implements each, "
                   "or dismiss it with a reason)")
    for rule in rec.rule_set.rules:
        if rule.clause_ref and rule.clause_ref not in refs:
            out.append(f"{rule.rule_id} cites {rule.clause_ref}, which is not in "
                       f"{rec.rule_set.portfolio_id}'s mandate")
        out.extend(validate_rule(rule))
    return out


class MandateGovernance:
    def __init__(self, store, clauses: Callable[[str], list[Clause]], audit,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self.store, self.clauses, self.audit, self.now = store, clauses, audit, now

    # ---- draft ---------------------------------------------------------------------------------
    def draft(self, user_id: str, portfolio_id: str, effective_from: date) -> RuleSetRecord:
        if not self.store.can_draft(user_id, portfolio_id):
            raise NotEntitled(f"{user_id} may not draft mandate rules for {portfolio_id}")
        self._not_retroactive(effective_from)
        mandate = self.clauses(portfolio_id)
        if not mandate:
            raise GovernanceError(f"{portfolio_id} has no mandate clauses on record to draft from")
        drafts, _ = draft_rules(mandate)
        existing = self.store.records(user_id, portfolio_id)
        version = max((r.rule_set.version for r in existing), default=0) + 1
        rules = tuple(Rule(f"{portfolio_id}-v{version}-R{i}", d.rule_type, dict(d.params), d.clause_ref)
                      for i, d in enumerate(drafts, start=1))
        rec = RuleSetRecord(RuleSet(f"RS-{portfolio_id}-v{version}", portfolio_id, version, effective_from,
                                    FAR_FUTURE, "draft", rules),
                            created_by=user_id, created_at=self.now(),
                            # Every clause no drafted rule implements needs a person's decision.
                            open_clauses=tuple(c.clause_ref for c in mandate
                                               if c.clause_ref not in {d.clause_ref for d in drafts}))
        self.store.create(user_id, rec)
        self._audit(user_id, "rule_set_drafted", rec, rules=len(rules), open_clauses=list(rec.open_clauses))
        return rec

    # ---- complete ------------------------------------------------------------------------------
    def set_params(self, user_id: str, rule_set_id: str, rule_id: str, params: dict) -> RuleSetRecord:
        rec = self._editable(user_id, rule_set_id)
        rules = list(rec.rule_set.rules)
        idx = next((i for i, r in enumerate(rules) if r.rule_id == rule_id), None)
        if idx is None:
            raise GovernanceError(f"Rule {rule_id} is not in {rule_set_id}")
        rules[idx] = replace(rules[idx], params={**rules[idx].params, **params})
        rec = replace(rec, rule_set=replace(rec.rule_set, rules=tuple(rules)))
        self.store.save(user_id, rec)
        self._audit(user_id, "rule_edited", rec, rule_id=rule_id, params=params)
        return rec

    def add_rule(self, user_id: str, rule_set_id: str, rule_type: str, params: dict, clause_ref: str) -> RuleSetRecord:
        rec = self._editable(user_id, rule_set_id)
        if rule_type not in RULE_TYPES:
            raise GovernanceError(f"Unsupported rule type {rule_type!r}; supported: {', '.join(RULE_TYPES)}")
        rs = rec.rule_set
        if clause_ref not in {c.clause_ref for c in self.clauses(rs.portfolio_id)}:
            raise GovernanceError(f"{clause_ref} is not in {rs.portfolio_id}'s mandate; every rule must cite a clause "
                                  "that exists")
        rule = Rule(f"{rs.portfolio_id}-v{rs.version}-R{len(rs.rules) + 1}", rule_type, dict(params), clause_ref)
        rec = replace(rec, rule_set=replace(rs, rules=(*rs.rules, rule)),
                      open_clauses=tuple(c for c in rec.open_clauses if c != clause_ref))
        self.store.save(user_id, rec)
        self._audit(user_id, "rule_added", rec, rule_id=rule.rule_id, rule_type=rule_type, clause_ref=clause_ref)
        return rec

    def dismiss_clause(self, user_id: str, rule_set_id: str, clause_ref: str, reason: str) -> RuleSetRecord:
        rec = self._editable(user_id, rule_set_id)
        if clause_ref not in rec.open_clauses:
            raise GovernanceError(f"{clause_ref} is not awaiting review on {rule_set_id}")
        if not reason.strip():
            raise GovernanceError("A reason is required to dismiss a clause")
        rec = replace(rec, open_clauses=tuple(c for c in rec.open_clauses if c != clause_ref),
                      dismissed=(*rec.dismissed, (clause_ref, reason, user_id)))
        self.store.save(user_id, rec)
        self._audit(user_id, "clause_dismissed", rec, clause_ref=clause_ref, reason=reason)
        return rec

    # ---- decide --------------------------------------------------------------------------------
    def approve(self, user_id: str, rule_set_id: str) -> RuleSetRecord:
        rec = self._get(user_id, rule_set_id)
        rs = rec.rule_set
        if not self.store.is_reviewer(user_id, rs.portfolio_id):
            raise NotEntitled(f"Only a mandate reviewer for {rs.portfolio_id} may approve its rule sets")
        if rs.status != "draft":
            raise GovernanceError(f"{rule_set_id} is {rs.status}; only a draft can be approved")
        if user_id == rec.created_by:
            raise GovernanceError(f"Four-eyes rule: {user_id} created {rule_set_id} and cannot approve it")
        if problems := self.problems(rec):
            raise GovernanceError("Not ready for approval: " + "  ".join(problems))
        self._not_retroactive(rs.effective_from)

        approved = [r for r in self.store.records(user_id, rs.portfolio_id) if r.rule_set.status == "approved"]
        start = rs.effective_from
        covering = [r for r in approved if r.rule_set.effective_from <= start < r.rule_set.effective_to]
        if any(r.rule_set.effective_from == start for r in covering):
            raise GovernanceError(f"Version {covering[0].rule_set.version} already starts on {start}; "
                                  "choose a later effective date")
        later = [r.rule_set.effective_from for r in approved if r.rule_set.effective_from > start]
        end = min([rs.effective_to, *later])
        closed = replace(covering[0], rule_set=replace(covering[0].rule_set, effective_to=start)) if covering else None
        new = replace(rec, rule_set=replace(rs, status="approved", effective_to=end),
                      approved_by=user_id, approved_at=self.now())
        self.store.approve(user_id, new, closed)
        self._audit(user_id, "rule_set_approved", new, effective_from=str(start), effective_to=str(end),
                    closed=closed.rule_set.rule_set_id if closed else None)
        return new

    def reject(self, user_id: str, rule_set_id: str, reason: str) -> RuleSetRecord:
        rec = self._get(user_id, rule_set_id)
        if not self.store.is_reviewer(user_id, rec.rule_set.portfolio_id):
            raise NotEntitled(f"Only a mandate reviewer for {rec.rule_set.portfolio_id} may reject its rule sets")
        if rec.rule_set.status != "draft":
            raise GovernanceError(f"{rule_set_id} is {rec.rule_set.status}; only a draft can be rejected")
        if not reason.strip():
            raise GovernanceError("A reason is required to reject a rule set")
        rec = replace(rec, rule_set=replace(rec.rule_set, status="rejected"), decision_note=reason)
        self.store.save(user_id, rec)
        self._audit(user_id, "rule_set_rejected", rec, reason=reason)
        return rec

    def get(self, user_id: str, rule_set_id: str) -> RuleSetRecord:
        return self._get(user_id, rule_set_id)

    def problems(self, rec: RuleSetRecord) -> list[str]:
        """Approval blockers, checked against the portfolio's mandate as it stands now."""
        if rec.rule_set.status != "draft":
            return []
        return approval_problems(rec, self.clauses(rec.rule_set.portfolio_id))

    def view(self, rec: RuleSetRecord) -> dict:
        return rec.view(self.problems(rec))

    # ---- helpers -------------------------------------------------------------------------------
    def _get(self, user_id: str, rule_set_id: str) -> RuleSetRecord:
        rec = self.store.get(user_id, rule_set_id)
        if rec is None or not self.store.can_draft(user_id, rec.rule_set.portfolio_id):
            raise NotEntitled(f"{user_id} may not access {rule_set_id}")
        return rec

    def _editable(self, user_id: str, rule_set_id: str) -> RuleSetRecord:
        rec = self._get(user_id, rule_set_id)
        if rec.rule_set.status != "draft":
            raise GovernanceError(f"{rule_set_id} is {rec.rule_set.status}; rules can change only while it is a draft")
        if user_id != rec.created_by and not self.store.is_reviewer(user_id, rec.rule_set.portfolio_id):
            raise NotEntitled(f"Only the creator or a mandate reviewer may edit {rule_set_id}")
        return rec

    def _not_retroactive(self, effective_from: date) -> None:
        today = self.now().date()
        if effective_from < today:
            raise GovernanceError(f"Effective date {effective_from} is in the past; mandate changes cannot be "
                                  "retroactive, because past proposals were governed by the rules then in force")

    def _audit(self, user_id: str, event: str, rec: RuleSetRecord, **detail) -> None:
        self.audit.record(None, user_id, event, rule_set_id=rec.rule_set.rule_set_id,
                          portfolio_id=rec.rule_set.portfolio_id, version=rec.rule_set.version, **detail)


# ---- stores ------------------------------------------------------------------------------------
class InMemoryMandateStore:
    """Rule sets live in the seed's list, so the in-memory repository sees approvals immediately."""

    def __init__(self, seed) -> None:
        self.seed = seed
        self.meta: dict[str, RuleSetRecord] = {}
        for rs in seed.rule_sets:
            self.meta[rs.rule_set_id] = RuleSetRecord(rs, "seed", datetime(2026, 1, 1, tzinfo=UTC), "seed")

    def can_draft(self, user_id: str, portfolio_id: str) -> bool:
        return (user_id, portfolio_id) in self.seed.entitlements or self.is_reviewer(user_id, portfolio_id)

    def is_reviewer(self, user_id: str, portfolio_id: str) -> bool:
        return (user_id, portfolio_id) in self.seed.reviewers

    def records(self, user_id: str, portfolio_id: str) -> list[RuleSetRecord]:
        return [self._current(rs.rule_set_id) for rs in self.seed.rule_sets if rs.portfolio_id == portfolio_id]

    def get(self, user_id: str, rule_set_id: str) -> RuleSetRecord | None:
        return self._current(rule_set_id) if rule_set_id in self.meta else None

    def create(self, user_id: str, rec: RuleSetRecord) -> None:
        if rec.rule_set.rule_set_id in self.meta:
            raise GovernanceError(f"{rec.rule_set.rule_set_id} already exists")
        self.seed.rule_sets.append(rec.rule_set)
        self.meta[rec.rule_set.rule_set_id] = rec

    def save(self, user_id: str, rec: RuleSetRecord) -> None:
        self._put(rec)

    def approve(self, user_id: str, new: RuleSetRecord, closed: RuleSetRecord | None) -> None:
        if closed:
            self._put(closed)
        self._put(new)

    def _current(self, rule_set_id: str) -> RuleSetRecord:
        rs = next(r for r in self.seed.rule_sets if r.rule_set_id == rule_set_id)
        return replace(self.meta[rule_set_id], rule_set=rs)

    def _put(self, rec: RuleSetRecord) -> None:
        rid = rec.rule_set.rule_set_id
        self.seed.rule_sets = [rec.rule_set if r.rule_set_id == rid else r for r in self.seed.rule_sets]
        self.meta[rid] = rec


class PostgresMandateStore:
    """Writes run as copilot_app with app.user_id set, so row-level security and the governance
    triggers in migration 006 apply to every change."""

    COLS = ("rule_set_id", "portfolio_id", "version", "effective_from", "effective_to", "status", "approved_by",
            "created_by", "created_at", "approved_at", "open_clauses", "decision_note", "dismissed_clauses")

    def __init__(self, conn) -> None:
        self.conn = conn

    def _scoped(self, user_id: str):
        cur = self.conn.cursor()
        cur.execute("SET LOCAL ROLE copilot_app")
        cur.execute("SELECT set_config('app.user_id', %s, true)", (user_id,))
        return cur

    def _exists(self, table: str, user_id: str, portfolio_id: str) -> bool:
        with self.conn.transaction():
            cur = self.conn.cursor()
            cur.execute(f"SELECT 1 FROM {table} WHERE user_id = %s AND portfolio_id = %s", (user_id, portfolio_id))
            return cur.fetchone() is not None

    def can_draft(self, user_id: str, portfolio_id: str) -> bool:
        return self._exists("entitlement", user_id, portfolio_id) or self.is_reviewer(user_id, portfolio_id)

    def is_reviewer(self, user_id: str, portfolio_id: str) -> bool:
        return self._exists("mandate_reviewer", user_id, portfolio_id)

    def _load(self, user_id: str, where: str, arg: str) -> list[RuleSetRecord]:
        with self.conn.transaction():
            cur = self._scoped(user_id)
            cur.execute(f"SELECT {', '.join('rs.' + c for c in self.COLS)}, r.rule_id, r.rule_type, r.params, "
                        f"r.clause_ref FROM rule_set rs LEFT JOIN rule r USING (rule_set_id) WHERE rs.{where} = %s "
                        "ORDER BY rs.version, r.rule_id", (arg,))
            rows = cur.fetchall()
        grouped: dict[str, list] = {}
        for row in rows:
            grouped.setdefault(row[0], []).append(row)
        out = []
        n = len(self.COLS)
        for rows_ in grouped.values():
            h = dict(zip(self.COLS, rows_[0][:n]))
            rules = tuple(sorted((Rule(r[n], r[n + 1], r[n + 2], r[n + 3]) for r in rows_ if r[n] is not None),
                                 key=lambda r: int(r.rule_id.rsplit("R", 1)[1])))
            rs = RuleSet(h["rule_set_id"], h["portfolio_id"], h["version"], h["effective_from"], h["effective_to"],
                         h["status"], rules)
            out.append(RuleSetRecord(rs, h["created_by"], h["created_at"], h["approved_by"], h["approved_at"],
                                     tuple(h["open_clauses"] or ()), h["decision_note"],
                                     tuple(tuple(d) for d in (h["dismissed_clauses"] or ()))))
        return out

    def records(self, user_id: str, portfolio_id: str) -> list[RuleSetRecord]:
        return self._load(user_id, "portfolio_id", portfolio_id)

    def get(self, user_id: str, rule_set_id: str) -> RuleSetRecord | None:
        found = self._load(user_id, "rule_set_id", rule_set_id)
        return found[0] if found else None

    def create(self, user_id: str, rec: RuleSetRecord) -> None:
        rs = rec.rule_set
        with self.conn.transaction():
            cur = self._scoped(user_id)
            cur.execute("INSERT INTO rule_set (rule_set_id, portfolio_id, version, effective_from, effective_to, "
                        "status, created_by, created_at, open_clauses) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        (rs.rule_set_id, rs.portfolio_id, rs.version, rs.effective_from, rs.effective_to, rs.status,
                         rec.created_by, rec.created_at, json.dumps(list(rec.open_clauses))))
            self._write_rules(cur, rs)

    def save(self, user_id: str, rec: RuleSetRecord) -> None:
        rs = rec.rule_set
        with self.conn.transaction():
            cur = self._scoped(user_id)
            if rs.status == "draft":          # rules can change only while the set is a draft
                self._write_rules(cur, rs)
            cur.execute("UPDATE rule_set SET status = %s, open_clauses = %s, decision_note = %s, dismissed_clauses = %s "
                        "WHERE rule_set_id = %s",
                        (rs.status, json.dumps(list(rec.open_clauses)), rec.decision_note,
                         json.dumps([list(d) for d in rec.dismissed]), rs.rule_set_id))

    def approve(self, user_id: str, new: RuleSetRecord, closed: RuleSetRecord | None) -> None:
        with self.conn.transaction():            # both changes or neither
            cur = self._scoped(user_id)
            if closed:
                cur.execute("UPDATE rule_set SET effective_to = %s WHERE rule_set_id = %s",
                            (closed.rule_set.effective_to, closed.rule_set.rule_set_id))
            rs = new.rule_set
            cur.execute("UPDATE rule_set SET status = 'approved', approved_by = %s, approved_at = %s, "
                        "effective_to = %s WHERE rule_set_id = %s AND status = 'draft'",
                        (new.approved_by, new.approved_at, rs.effective_to, rs.rule_set_id))
            if cur.rowcount != 1:
                raise GovernanceError(f"{rs.rule_set_id} is no longer a draft")

    @staticmethod
    def _write_rules(cur, rs: RuleSet) -> None:
        for r in rs.rules:
            cur.execute("INSERT INTO rule (rule_id, rule_set_id, rule_type, params, clause_ref) "
                        "VALUES (%s, %s, %s, %s::jsonb, %s) ON CONFLICT (rule_id) DO UPDATE "
                        "SET rule_type = EXCLUDED.rule_type, params = EXCLUDED.params, clause_ref = EXCLUDED.clause_ref",
                        (r.rule_id, rs.rule_set_id, r.rule_type, json.dumps(r.params), r.clause_ref))
