"""Evaluation harness.  Writes results/eval_results.md and prints the same table.

Offline (default): the in-memory stack with the deterministic stub parser.  Parsing accuracy in this
mode measures the stub, not a model; every other row measures the real pipeline logic.
Live (--live): parsing and narratives use LiteLLMClient (Ollama locally, Bedrock externally).

Run: python -m copilot.eval.run_eval [--live]
"""
from __future__ import annotations

import argparse
import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from pydantic import ValidationError

from copilot.analytics import portfolio_duration, tracking_error_bps
from copilot.compliance.rules import resolve_rule_set
from copilot.data.repository import InMemoryRepository, NotEntitled
from copilot.data.seed import AS_OF, RECORDED_AT, build_seed
from copilot.eval import scenarios
from copilot.gateway.policy import Route
from copilot.parsing.intent import Intent, semantic_check
from copilot.parsing.llm_parse import parse_request
from copilot.parsing.stub_client import StubClient
from copilot.portfolio import vectors
from copilot.rag.citations import Clause, ClauseIndex, HashingEmbedder, citation_recall
from copilot.report import Row, validate_narrative
from copilot.workflow.engine import Crash, Engine, EngineConfig
from copilot.workflow.state import State
from copilot.workflow.store import AuditLog, InMemoryProposalStore

ROOT = Path(__file__).resolve().parents[3]
FIELDS = ("duration_change_years", "bucket", "bucket_active_change", "max_turnover", "max_te_bps")


def engine(seed=None, parser=None, store=None, crash_after=None, narrative_client=None) -> Engine:
    return Engine(InMemoryRepository(seed or build_seed()), store or InMemoryProposalStore(),
                  parser or StubClient(), AuditLog(), EngineConfig(narrative_client=narrative_client),
                  crash_after=crash_after)


def run(live: bool) -> list[tuple[str, str, str, str]]:
    from copilot.parsing.llm_parse import LiteLLMClient
    client = LiteLLMClient() if live else StubClient()
    data = json.loads((ROOT / "eval" / "labeled_requests.json").read_text())
    rows: list[tuple[str, str, str, str]] = []
    add = lambda area, test, target, result: rows.append((area, test, target, result))

    # Parsing accuracy and route mix
    exact, routes = 0, {"local": 0, "external": 0, "failed": 0}
    for case in data["labeled"]:
        out = parse_request(case["request"], client)
        routes[out.route or "failed"] += 1
        if out.intent and all(_eq(getattr(out.intent, f), case["expected"].get(f)) for f in FIELDS):
            exact += 1
    n = len(data["labeled"])
    add("Parsing", f"{n} labeled requests, exact match ({'live models' if live else 'stub, not a model'})",
        "90% or better", f"{exact}/{n} ({exact / n:.0%}); routes {routes}")

    caught = by_schema = 0
    for c in data["valid_but_wrong"]:
        try:
            intent = Intent(**c["wrong_parse"])
        except ValidationError:          # out-of-range values are rejected before semantic checks run
            caught, by_schema = caught + 1, by_schema + 1
            continue
        caught += any(i.problem == c["problem"] for i in semantic_check(c["request"], intent))
    add("Parsing", f"{len(data['valid_but_wrong'])} wrong parses (2 reversed direction, 2 wrong unit, 2 wrong bucket) caught", "All",
        f"{caught}/{len(data['valid_but_wrong'])} ({by_schema} by schema bounds, rest by semantic checks)")

    # Rule resolution
    e = engine(scenarios.without_rule_sets(build_seed()), client)
    p = e.submit("user-a", "P1", scenarios.DEMO_REQUEST, "rules", AS_OF, RECORDED_AT)
    add("Rule resolution", "Proposals created past input resolution without an approved rule set", "0",
        "0" if p.state == State.BLOCKED else "1")

    # Citations
    seed = build_seed()
    index = ClauseIndex(HashingEmbedder())
    index.add([Clause(**m) for m in seed.mandates])
    recall = citation_recall(resolve_rule_set(seed.rule_sets, "P1", AS_OF), index)
    add("Citations", "Each rule's source clause in the top 3 (offline hashing embedder)", "100%", f"{recall:.0%}")

    # Math fixture
    w, bench = np.array([0.5, 0.3, 0.2]), np.array([0.4, 0.4, 0.2])
    ok = abs(portfolio_duration(w, np.array([2.0, 6.0, 10.0])) - 4.8) < 1e-12 and \
        abs(tracking_error_bps(w, bench, np.diag([0.0004, 0.0009, 0.0016])) - 36.0555) < 1e-3
    add("Math", "Hand-calculated three-bond fixture (4.80 years, 36.06 bps)", "Exact match", "Pass" if ok else "Fail")

    # Rounding
    e = engine(scenarios.rounding_breach(build_seed()), client)
    p = e.approve("user-a", e.submit("user-a", "P1", "Shorten duration by 0.5 years and keep tracking error "
                                     "under 75 bps", "round", AS_OF, RECORDED_AT).proposal_id)
    add("Rounding", "Seeded case: issuer cap 2.9%, $1,000,000 lots", "Blocked", p.state.value.capitalize())

    # Sector cap enforced by the optimizer, not only by the final check
    seed_ = build_seed()
    bonds_ = {b["bond_id"]: b for b in seed_.bonds}

    def treasury_change(result: dict) -> float:
        return sum(t["weight_change"] for t in result.get("trades", [])
                   if bonds_[t["bond_id"]]["sector"] == "Treasury")

    e = engine(build_seed(), client)
    uncapped = e.approve("user-a", e.submit("user-a", "P1", scenarios.DEMO_REQUEST, "uncapped", AS_OF,
                                            RECORDED_AT).proposal_id)
    e = engine(scenarios.sector_cap(build_seed()), client)
    p = e.approve("user-a", e.submit("user-a", "P1", scenarios.DEMO_REQUEST, "sector", AS_OF,
                                     RECORDED_AT).proposal_id)
    snap_ = InMemoryRepository(seed_).snapshot("user-a", "P1", AS_OF, RECORDED_AT)
    v_ = vectors(snap_)
    held = sum(w for w, b in zip(v_.current, v_.bonds) if b["sector"] == "Treasury")
    after = held + treasury_change(p.result)
    add("Sector cap", f"Demonstration request with Treasuries capped at {scenarios.TREASURY_CAP:.1%} (IPS 4.4; "
        f"{held:.2%} held)", "Ready and within the cap",
        f"{p.state.value.capitalize()}; Treasuries {held:.2%} to {after:.2%} "
        f"(uncapped: to {held + treasury_change(uncapped.result):.2%}); {len(p.result.get('trades', []))} trades")

    # Mandate duration band (IPS 3.1): within +/- 1.5 years of the benchmark
    e = engine(parser=client)
    inside = e.approve("user-a", e.submit("user-a", "P1", "Lengthen duration by 0.6 years", "band-in", AS_OF,
                                          RECORDED_AT).proposal_id)
    outside = e.approve("user-a", e.submit("user-a", "P1", "Lengthen duration by 1.0 years", "band-out", AS_OF,
                                           RECORDED_AT).proposal_id)
    active_in = {r["metric"]: r for r in inside.result.get("report", [])}.get("Active duration", {}).get("after")
    names_clause = "IPS 3.1" in (outside.error or "")
    add("Duration band", "P1 is +0.80 years active; lengthen by 0.6 (inside +/- 1.5) and by 1.0 (outside)",
        "Inside ready; outside blocked, clause named, not relaxed",
        f"Inside {inside.state.value} at {active_in:+.2f} years active; outside {outside.state.value}"
        f"{', cites IPS 3.1' if names_clause else ''}"
        f"{', no relaxation offered' if outside.result.get('relaxation') is None else ', RELAXATION OFFERED'}")

    # Mandate onboarding: drafted from the policy text, completed, approved by a second person
    from datetime import UTC as _UTC
    from datetime import date as _date
    from datetime import datetime as _datetime

    from copilot.compliance.governance import GovernanceError, InMemoryMandateStore, MandateGovernance
    gseed = build_seed()
    gseed.mandates += [{"portfolio_id": "P1", "clause_ref": "IPS 4.4",
                        "body": "Obligations of the U.S. Treasury shall not exceed 24.5% of the Account's assets."},
                       {"portfolio_id": "P1", "clause_ref": "IPS 4.6", "body": "Derivatives are prohibited."}]
    gov = MandateGovernance(InMemoryMandateStore(gseed),
                            lambda pid: [Clause(**m) for m in gseed.mandates if m["portfolio_id"] == pid],
                            AuditLog(), now=lambda: _datetime(2026, 12, 13, tzinfo=_UTC))
    draft = gov.draft("user-a", "P1", _date(2026, 12, 15))
    drafted, open_at_draft = len(draft.rule_set.rules), list(draft.open_clauses)
    refusals = []
    derivatives_open = "IPS 4.6" in draft.open_clauses
    for actor, label in (("user-c", "incomplete"), ("user-a", "not a reviewer")):
        try:
            gov.approve(actor, draft.rule_set.rule_set_id)
        except (GovernanceError, NotEntitled):
            refusals.append(label)
    rsid = draft.rule_set.rule_set_id
    excl = next(r for r in draft.rule_set.rules if r.rule_type == "exclusion")
    gov.set_params("user-c", rsid, excl.rule_id, {"bond_ids": ["SYN00013"]})
    gov.add_rule("user-c", rsid, "sector_max", {"sector": "Treasury", "max_weight": 0.245}, "IPS 4.4")
    for ref, why in (("IPS 2.1", "Objective, not a limit"), ("IPS 6.1", "Reporting obligation, not a limit")):
        gov.dismiss_clause("user-c", rsid, ref, why)
    try:                                               # derivatives clause still undecided
        gov.approve("user-c", rsid)
        refusals.append("UNDECIDED CLAUSE ALLOWED")
    except GovernanceError:
        refusals.append("undecided clause")
    gov.dismiss_clause("user-c", rsid, "IPS 4.6", "Eligible universe holds cash bonds only")
    approved = gov.approve("user-c", rsid)
    own = gov.draft("user-c", "P1", _date(2026, 12, 20))
    try:
        gov.approve("user-c", own.rule_set.rule_set_id)
        refusals.append("SELF-APPROVAL ALLOWED")
    except GovernanceError:
        refusals.append("self-approval")
    governing = resolve_rule_set(gseed.rule_sets, "P1", _date(2026, 12, 20)).rule_set_id
    add("Mandate onboarding", f"Draft from policy text ({drafted} rules drafted; {len(open_at_draft)} clauses open, "
        f"including \"Derivatives are prohibited\": {'yes' if derivatives_open else 'NO'}); complete; approve",
        "Every clause decided; four-eyes; then governs",
        f"Refused: {', '.join(refusals)}; approved {approved.rule_set.rule_set_id} by "
        f"{approved.approved_by} (drafted by {approved.created_by}); governs 2026-12-20: {governing}")

    # Valuation: a held position with no analytics stops the proposal
    vseed = build_seed()
    missing_bond = scenarios.unvalued_holding(vseed)
    p = engine(vseed, client).submit("user-a", "P1", scenarios.DEMO_REQUEST, "val", AS_OF, RECORDED_AT)
    add("Valuation", "A held position has no analytics record", "Blocked, position named",
        f"{p.state.value.capitalize()}{', names ' + missing_bond if missing_bond in (p.error or '') else ''}")

    # Idempotency scoped to the caller and bound to the request
    e = engine(parser=client)
    a = e.submit("user-a", "P1", scenarios.DEMO_REQUEST, "shared", AS_OF, RECORDED_AT)
    b = e.submit("user-b", "P2", "Lengthen duration by 0.2 years", "shared", AS_OF, RECORDED_AT)
    from copilot.workflow.store import IdempotencyConflict
    try:
        e.submit("user-a", "P1", "Shorten duration by 0.25 years", "shared", AS_OF, RECORDED_AT)
        conflict = "returned the earlier proposal"
    except IdempotencyConflict:
        conflict = "rejected"
    add("Idempotency scope", "Two users reuse one key; one user reuses a key with an edited request",
        "Separate proposals; edit rejected",
        f"{'Separate proposals' if a.proposal_id != b.proposal_id else 'SHARED PROPOSAL'}; edit {conflict}")

    # Infeasibility
    infeasible = ["Shorten duration by 1.0 years and keep turnover under 3%",
                  "Shorten duration by 0.8 years and keep turnover under 2%",
                  "Lengthen duration by 0.6 years and keep turnover under 1%"]
    confirmed = on_rounded = 0
    for i, req in enumerate(infeasible):
        e = engine(parser=client)
        p = e.approve("user-a", e.submit("user-a", "P1", req, f"inf{i}", AS_OF, RECORDED_AT).proposal_id)
        relax = p.result.get("relaxation")
        if p.state == State.BLOCKED and relax:
            confirmed += 1
            on_rounded += relax["basis"] == "rounded_and_compliant"
    add("Infeasibility", f"{len(infeasible)} infeasible requests; turnover relaxation found, then re-run through "
        "lot rounding and final compliance", "Every time",
        f"{confirmed}/{len(infeasible)} relaxations found; {on_rounded}/{confirmed} pass on rounded trades")
    e = engine(scenarios.rounding_breach(build_seed()), client)
    p = e.approve("user-a", e.submit("user-a", "P1", "Shorten duration by 0.8 years and keep turnover under 2%",
                                     "inf-round", AS_OF, RECORDED_AT).proposal_id)
    basis = (p.result.get("relaxation") or {}).get("basis")
    add("Relaxation claims", "Relaxation whose rounded trades breach the issuer cap ($1,000,000 lots, 2.9% cap)",
        "Labeled continuous only", f"Basis: {basis}; "
        f"{'reasons listed' if 'does not pass' in (p.result.get('relaxation') or {}).get('message', '') else 'NO REASONS'}")

    # Minimum change: requests do exactly what they ask, and nothing else
    e = engine(parser=client)
    p = e.approve("user-a", e.submit("user-a", "P1", "Shorten duration by 0.25 years", "minchg", AS_OF,
                                     RECORDED_AT).proposal_id)
    rows_ = {r["metric"]: r for r in p.result["report"]}
    dts = rows_["Active DTS, Energy"]
    te = rows_["Tracking error (annualized)"]
    kept = abs(dts["after"] - dts["before"]) <= 0.15 * abs(dts["before"])
    add("Minimum change", "Duration-only request; Energy credit overweight not requested to change",
        "Overweight kept", f"{'Kept' if kept else 'Unwound'}: active Energy DTS {dts['before']} to {dts['after']}; "
        f"tracking error {te['before']} to {te['after']} bps; one-way turnover "
        f"{rows_['One-way turnover']['after']}%")
    seed = build_seed()
    e = engine(seed, client)
    p = e.approve("user-a", e.submit("user-a", "P1", "Add A industrials by 1 points", "add", AS_OF,
                                     RECORDED_AT).proposal_id)
    from copilot.optimizer.solve import bucket_mask
    bonds = {b["bond_id"]: b for b in seed.bonds}
    added = sum(t["weight_change"] for t in p.result["trades"]
                if bucket_mask([bonds[t["bond_id"]]], "Industrials|A")[0])
    add("Bucket targets", "\"Add A industrials by 1 point\" (exact rating band, +/- 0.25% tolerance)",
        "+1.00% +/- 0.25%", f"{added:+.2%} to A industrials; one-way turnover "
        f"{p.result['turnover_one_way']:.2%}")

    # Narrative
    e = engine(parser=client, narrative_client=client if live else None)
    p = e.approve("user-a", e.submit("user-a", "P1", scenarios.DEMO_REQUEST, "narr", AS_OF, RECORDED_AT).proposal_id)
    report = [Row(**r) for r in p.result["report"]]
    bad = validate_narrative(p.result["narrative"], report)
    add("Narrative", f"Figures in the narrative that map to the report ({p.result['narrative_source']})", "100%",
        "100%" if not bad else f"unmatched: {bad}")

    # Entitlements
    denied = 0
    e = engine(parser=client)
    pa = e.submit("user-a", "P1", scenarios.DEMO_REQUEST, "ent", AS_OF, RECORDED_AT)
    for attempt in (lambda: e.get("user-b", pa.proposal_id), lambda: e.submit("user-b", "P1", "x", "e2", AS_OF,
                                                                              RECORDED_AT)):
        try:
            attempt()
        except NotEntitled:
            denied += 1
    add("Entitlements", "User B requests User A's proposal and portfolio (service layer; web and MCP in tests)",
        "Denied", f"{denied}/2 denied")

    # Routing
    e = engine(parser=StubClient(fail_routes={Route.LOCAL}))
    p = e.submit("user-a", "P1", "Shorten duration by 0.5 years by selling $5mm of SYN00063", "route", AS_OF,
                 RECORDED_AT)
    add("Routing", "Holdings-bearing request whose local parse fails", "Fallback denied",
        "Denied with status" if p.state == State.FAILED and "not permitted" in (p.error or "") else "Not denied")

    # Idempotency
    e = engine(parser=client)
    a = e.submit("user-a", "P1", scenarios.DEMO_REQUEST, "idem", AS_OF, RECORDED_AT)
    b = e.submit("user-a", "P1", scenarios.DEMO_REQUEST, "idem", AS_OF, RECORDED_AT)
    add("Idempotency", "Same request retried with the same key", "Same proposal ID",
        "Same" if a.proposal_id == b.proposal_id else "Different")

    # Recovery
    store, seed = InMemoryProposalStore(), build_seed()
    crashing = engine(seed, client, store, crash_after=lambda s: s == State.APPROVED)
    p = crashing.submit("user-a", "P1", scenarios.DEMO_REQUEST, "rec", AS_OF, RECORDED_AT)
    try:
        crashing.approve("user-a", p.proposal_id)
    except Crash:
        pass
    engine(seed, client, store).resume_all()
    add("Recovery", "Worker killed after approval, then restarted", "Resumes, approval kept",
        store.get(p.proposal_id).state.value.capitalize())

    # Lineage
    seed = build_seed()
    e = engine(seed, client)
    first = e.approve("user-a", e.submit("user-a", "P1", scenarios.DEMO_REQUEST, "l1", AS_OF, RECORDED_AT).proposal_id)
    scenarios.late_rating_correction(seed)
    replay = e.approve("user-a", e.submit("user-a", "P1", scenarios.DEMO_REQUEST, "l2", AS_OF,
                                          RECORDED_AT).proposal_id)
    later = e.approve("user-a", e.submit("user-a", "P1", scenarios.DEMO_REQUEST, "l3", AS_OF,
                                         scenarios.LATE_CORRECTION_AT).proposal_id)
    reproduced = replay.result["trades"] == first.result["trades"] and replay.result["report"] == first.result["report"]
    changed = later.result["report"] != first.result["report"]
    add("Lineage", "Late rating correction; rerun at original known-as-of date", "Original reproduced",
        f"{'Reproduced' if reproduced else 'Not reproduced'}; corrected run's risk report "
        f"{'reflects the correction' if changed else 'is unchanged'}")

    # Load
    e = engine(parser=client)
    def one(i: int) -> tuple[float, str, str, str]:
        user, pid = ("user-a", "P1") if i % 2 == 0 else ("user-b", "P2")
        t0 = time.perf_counter()
        p = e.submit(user, pid, scenarios.DEMO_REQUEST if pid == "P1" else "Lengthen duration by 0.2 years",
                     f"load-{i}", AS_OF, RECORDED_AT)
        p = e.approve(user, p.proposal_id)
        return time.perf_counter() - t0, p.proposal_id, user, p.requested_by
    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(one, range(20)))
    lat = sorted(r[0] for r in results)
    unique = len({r[1] for r in results}) == 20
    leaks = sum(r[2] != r[3] for r in results)
    add("Load", "20 concurrent requests across two users (in-memory, one process)", "p50 and p95; no leaks",
        f"p50 {statistics.median(lat):.2f}s, p95 {lat[int(0.95 * len(lat)) - 1]:.2f}s; "
        f"{'unique IDs' if unique else 'DUPLICATES'}; {leaks} cross-user")
    return rows


def _eq(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, float) or isinstance(b, float):
        return abs(float(a) - float(b)) < 1e-9
    return a == b


def to_markdown(rows) -> str:
    lines = ["| Area | Test | Target | Result |", "| --- | --- | --- | --- |"]
    lines += [f"| {a} | {t} | {g} | {r} |" for a, t, g, r in rows]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    args = ap.parse_args()
    md = to_markdown(run(args.live))
    out = ROOT / "results"
    out.mkdir(exist_ok=True)
    (out / ("eval_results_live.md" if args.live else "eval_results.md")).write_text(md)
    print(md)
