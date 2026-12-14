| Area | Test | Target | Result |
| --- | --- | --- | --- |
| Parsing | 24 labeled requests, exact match (stub, not a model) | 90% or better | 24/24 (100%); routes {'local': 24, 'external': 0, 'failed': 0} |
| Parsing | 6 wrong parses (direction and unit errors) caught | All | 6/6 (1 by schema bounds, rest by semantic checks) |
| Rule resolution | Proposals created past input resolution without an approved rule set | 0 | 0 |
| Citations | Each rule's source clause in the top 3 (offline hashing embedder) | 100% | 100% |
| Math | Hand-calculated three-bond fixture (4.80 years, 36.06 bps) | Exact match | Pass |
| Rounding | Seeded case: issuer cap 2.9%, $1,000,000 lots | Blocked | Blocked |
| Infeasibility | 3 infeasible requests; tested turnover relaxation re-solves | Every time | 3/3 |
| Minimum change | Duration-only request; Energy credit overweight not requested to change | Overweight kept | Kept: active Energy DTS 44.3 to 44.3; tracking error 83.7 to 60.6 bps; one-way turnover 1.07% |
| Bucket targets | "Add A industrials by 1 point" (exact rating band, +/- 0.25% tolerance) | +1.00% +/- 0.25% | +1.00% to A industrials; one-way turnover 1.25% |
| Narrative | Figures in the narrative that map to the report (template) | 100% | 100% |
| Entitlements | User B requests User A's proposal and portfolio (service layer; web and MCP in tests) | Denied | 2/2 denied |
| Routing | Holdings-bearing request whose local parse fails | Fallback denied | Denied with status |
| Idempotency | Same request retried with the same key | Same proposal ID | Same |
| Recovery | Worker killed after approval, then restarted | Resumes, approval kept | Ready |
| Lineage | Late rating correction; rerun at original known-as-of date | Original reproduced | Reproduced; corrected run's risk report reflects the correction |
| Load | 20 concurrent requests across two users (in-memory, one process) | p50 and p95; no leaks | p50 2.47s, p95 2.93s; unique IDs; 0 cross-user |
