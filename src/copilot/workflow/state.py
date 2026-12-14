"""Proposal state machine.  Every transition is persisted, so a restarted worker resumes safely."""
from __future__ import annotations

from enum import Enum


class State(str, Enum):
    REQUESTED = "requested"
    INPUTS_RESOLVED = "inputs_resolved"
    INTENT_PARSED = "intent_parsed"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    OPTIMIZED = "optimized"
    COMPLIANCE_CHECKED = "compliance_checked"
    READY = "ready"
    BLOCKED = "blocked"          # rule set unresolved, stale data, or compliance breach
    FAILED = "failed"            # recoverable: provider timeout or denied fallback


TRANSITIONS: dict[State, set[State]] = {
    State.REQUESTED: {State.INPUTS_RESOLVED, State.BLOCKED, State.FAILED},
    State.INPUTS_RESOLVED: {State.INTENT_PARSED, State.BLOCKED, State.FAILED},
    State.INTENT_PARSED: {State.AWAITING_APPROVAL, State.FAILED},
    State.AWAITING_APPROVAL: {State.APPROVED, State.REQUESTED},   # revise sends it back
    State.APPROVED: {State.OPTIMIZED, State.BLOCKED, State.FAILED},
    State.OPTIMIZED: {State.COMPLIANCE_CHECKED, State.BLOCKED},
    State.COMPLIANCE_CHECKED: {State.READY, State.BLOCKED},
    State.READY: set(),
    State.BLOCKED: {State.REQUESTED},
    State.FAILED: {State.REQUESTED, State.INPUTS_RESOLVED, State.APPROVED},  # retry from last good step
}


class IllegalTransition(Exception):
    pass


def advance(current: State, nxt: State) -> State:
    if nxt not in TRANSITIONS[current]:
        raise IllegalTransition(f"{current.value} -> {nxt.value}")
    return nxt
