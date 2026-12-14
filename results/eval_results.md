| Area | Test | Target | Result |
| --- | --- | --- | --- |
| Parsing | 24 labeled requests, exact match (stub, not a model) | 90% or better | 24/24 (100%); routes {'local': 24, 'external': 0, 'failed': 0} |
| Parsing | 6 wrong parses (direction and unit errors) caught | All | 6/6 (1 by schema bounds, rest by semantic checks) |
| Rule resolution | Proposals created past input resolution without an approved rule set | 0 | 0 |
| Citations | Each rule's source clause in the top 3 (offline hashing embedder) | 100% | 100% |
| Math | Hand-calculated three-bond fixture (4.80 years, 36.06 bps) | Exact match | Pass |
| Rounding | Seeded case: issuer cap 2.9%, $1,000,000 lots | Blocked | Blocked |
| Infeasibility | 3 infeasible requests; tested turnover relaxation re-solves | Every time | 3/3 |
| Narrative | Figures in the narrative that map to the report (template) | 100% | 100% |
| Entitlements | User B requests User A's proposal and portfolio (service layer; web and MCP in tests) | Denied | 2/2 denied |
| Routing | Holdings-bearing request whose local parse fails | Fallback denied | Denied with status |
| Idempotency | Same request retried with the same key | Same proposal ID | Same |
| Recovery | Worker killed after approval, then restarted | Resumes, approval kept | Ready |
| Lineage | Late rating correction; rerun at original known-as-of date | Original reproduced | Reproduced; corrected run differs |
| Load | 20 concurrent requests across two users (in-memory, one process) | p50 and p95; no leaks | p50 2.85s, p95 3.31s; unique IDs; 0 cross-user |
