| Area | Test | Target | Result |
| --- | --- | --- | --- |
| Parsing | 24 labeled requests, exact match (stub, not a model) | 90% or better | 24/24 (100%); routes {'local': 24, 'external': 0, 'failed': 0} |
| Parsing | 6 wrong parses (2 reversed direction, 2 wrong unit, 2 wrong bucket) caught | All | 6/6 (1 by schema bounds, rest by semantic checks) |
| Rule resolution | Proposals created past input resolution without an approved rule set | 0 | 0 |
| Citations | Each rule's source clause in the top 3 (offline hashing embedder) | 100% | 100% |
| Math | Hand-calculated three-bond fixture (4.80 years, 36.06 bps) | Exact match | Pass |
| Rounding | Seeded case: issuer cap 2.9%, $1,000,000 lots | Blocked | Blocked |
| Sector cap | Demonstration request with Treasuries capped at 24.5% (IPS 4.4; 24.14% held) | Ready and within the cap | Ready; Treasuries 24.14% to 24.50% (uncapped: to 25.64%); 10 trades |
| Duration band | P1 is +0.80 years active; lengthen by 0.6 (inside +/- 1.5) and by 1.0 (outside) | Inside ready; outside blocked, clause named, not relaxed | Inside ready at +1.40 years active; outside blocked, cites IPS 3.1, no relaxation offered |
| Mandate onboarding | Draft from policy text (4 rules drafted; 4 clauses open, including "Derivatives are prohibited": yes); complete; approve | Every clause decided; four-eyes; then governs | Refused: incomplete, not a reviewer, undecided clause, self-approval; approved RS-P1-v3 by user-c (drafted by user-a); governs 2026-12-20: RS-P1-v3 |
| Valuation | A held position has no analytics record | Blocked, position named | Blocked, names SYN00103 |
| Idempotency scope | Two users reuse one key; one user reuses a key with an edited request | Separate proposals; edit rejected | Separate proposals; edit rejected |
| Infeasibility | 3 infeasible requests; turnover relaxation found, then re-run through lot rounding and final compliance | Every time | 3/3 relaxations found; 3/3 pass on rounded trades |
| Relaxation claims | Relaxation whose rounded trades breach the issuer cap ($1,000,000 lots, 2.9% cap) | Labeled continuous only | Basis: continuous; reasons listed |
| Minimum change | Duration-only request; Energy credit overweight not requested to change | Overweight kept | Kept: active Energy DTS 44.3 to 44.3; tracking error 83.7 to 60.6 bps; one-way turnover 1.07% |
| Bucket targets | "Add A industrials by 1 point" (exact rating band, +/- 0.25% tolerance) | +1.00% +/- 0.25% | +1.00% to A industrials; one-way turnover 1.25% |
| Narrative | Figures in the narrative that map to the report (template) | 100% | 100% |
| Entitlements | User B requests User A's proposal and portfolio (service layer; web and MCP in tests) | Denied | 2/2 denied |
| Routing | Holdings-bearing request whose local parse fails | Fallback denied | Denied with status |
| Idempotency | Same request retried with the same key | Same proposal ID | Same |
| Recovery | Worker killed after approval, then restarted | Resumes, approval kept | Ready |
| Lineage | Late rating correction; rerun at original known-as-of date | Original reproduced | Reproduced; corrected run's risk report reflects the correction |
| Load | 20 concurrent requests across two users (in-memory, one process) | p50 and p95; no leaks | p50 2.48s, p95 2.78s; unique IDs; 0 cross-user |
