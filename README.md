# Fixed Income Rebalancing Copilot

This project allows a fixed income portfolio manager to request a rebalance in plain English and receive a tradable proposal that can be traced to the exact data, rules, and model versions used to produce it.  The language model interprets the request; a deterministic optimizer and rules engine make every decision; the portfolio manager approves the intent before anything is solved.  The copilot proposes trades and never sends orders.

All data in this repository is synthetic or public.  Treasury yields are sourced from FRED; every bond, spread, rating, and mandate is generated and labeled as synthetic.

## Architecture

```mermaid
flowchart LR
    PM[Portfolio manager] -->|Cognito sign-in| WEB[Web interface]
    AGENT[MCP client] -->|Bearer token| MCP[MCP server]
    WEB --> API[FastAPI service on ECS]
    MCP --> API
    API --> WF[Proposal state machine]
    WF --> GW{Routing policy}
    GW -->|Holdings: local only| OLL[Ollama in VPC]
    GW -->|Derived figures and mandate text| BR[Amazon Bedrock]
    WF --> OPT[cvxpy optimizer and lot rounding]
    OPT --> CMP[Compliance on rounded trades]
    WF --> PG[(PostgreSQL with RLS: point-in-time holdings, rule sets, proposals, audit log)]
    PG --- VEC[(pgvector: mandate clauses for citations)]
    WRK[Worker on ECS] --> WF
```

The language model only translates the request into a typed intent and drafts a narrative from the finished report.  The optimizer and compliance engine decide every trade, and the narrative is rejected in favor of a template if any figure in it does not match the report.

## Screenshot

The demonstration request after approval: the governing rule set with the policy clause behind each rule, the interpreted request the portfolio manager approved, the before-and-after report, and the rounded trade list.  From a local run on synthetic data.

![A ready rebalance proposal: rule set with citations, interpreted request, before-and-after report, and trade list](docs/images/proposal_ready.png)

## Measured Results

These results come from `python -m copilot.eval.run_eval` in offline mode: the in-memory stack, the deterministic stub parser in place of a language model, and a hashing embedder in place of Titan.  The parsing accuracy row therefore measures the stub, not a model; every other row exercises the real pipeline logic.  Results against the deployed system with Ollama and Bedrock are recorded with `--live` in `results/eval_results_live.md`.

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

Web and MCP entitlement boundaries, the Postgres store, and row-level security are covered separately in `tests/` (82 tests, including Postgres contracts when `TEST_DATABASE_URL` is set).

## Design Decisions

1. **Rules are data, not search results.**  Each portfolio has a versioned, effective-dated, approved rule set loaded by portfolio ID.  A proposal is blocked when no approved rule set applies.  pgvector supplies citations for each rule.
2. **Mandate onboarding is governed end to end.**  Rules are drafted from the policy text by deterministic extractors, which cover only some limit types, so every clause no extractor implements is left open for a person to decide; a clause such as "Derivatives are prohibited" can never be skipped.  The creator or a mandate reviewer completes the draft (for example, attaching the client's restricted list), adds a rule for an open clause, or dismisses it with a recorded reason, and a mandate reviewer who did not create it approves it (four-eyes).  Approval is checked against the portfolio's mandate as it stands at that moment: every clause needs a recorded disposition, every rule must cite a clause that exists in that mandate, every rule must be complete, and the start date may not be in the past; the version in force on that date is closed, so exactly one approved rule set applies on any date.  Drafts never govern a proposal.  The database enforces four-eyes approval and the immutability of approved rules independently of the service, and AI agents connected through MCP can draft and inspect rule sets but have no tool to approve them.
3. **Change as little as possible.**  The optimizer minimizes transaction costs plus the risk of the trade list itself, with the request and the mandate rules as constraints.  It does not pull the portfolio toward the benchmark unless the request sets a tracking-error limit, so deliberate active positions that the request does not mention are kept.  Each requested target is a band (duration within 0.05 years, a sector and rating bucket within 0.25% of NAV), and a small penalty centers the answer in the band rather than at its nearest edge.  Rating buckets match the letter rating exactly: "A" never includes AA or AAA.
4. **Every position is valued, or nothing is computed.**  Holdings and benchmark constituents are reconciled against the analytics snapshot before any calculation.  A held position with no analytics record would silently drop out of NAV, risk, and every mandate percentage, so the proposal is blocked with the position named.
5. **Compliance runs on what would be traded.**  Every supported mandate rule (issuer cap, investment grade floor, exclusion list, sector cap, and duration within a band of the benchmark) is a constraint in the optimizer, so a request with a compliant solution is never rejected at the final check; the optimizer refuses a rule type it does not handle.  A request the mandate forbids, such as a duration outside the band, is blocked with the rule and its clause named, and no relaxation is offered: only the portfolio manager's preferences are ever relaxed.  When a request is infeasible, the smallest tested relaxation of turnover or tracking error is found on continuous weights and then re-run through lot rounding and the final compliance check; it is described as meeting every target only if the rounded trades pass, and otherwise as continuous feasibility with the reasons it fails after rounding.  A solver that returns no answer is never reported as infeasibility: the proposal fails recoverably and can be retried.  Continuous weights are rounded to tradable lots, and holdings, cash, and every hard constraint are recomputed from the rounded trades.  A proposal that is feasible before rounding can still be blocked after it.  The requested targets are re-checked on the rounded trades as well; a miss larger than the report's display precision is listed as a warning on the proposal rather than a block, because it concerns the portfolio manager's preference, not the mandate.
6. **Routing enforces data policy.**  A policy check runs before any provider call.  Payloads that contain holdings go only to the self-hosted model inside the VPC; an external fallback for such a payload is denied with a clear status.
7. **Entitlements live in the data layer.**  Users sign in through Amazon Cognito; the server validates the token and maps the user to a scoped database session with row-level security.  The user's token is never forwarded downstream.
8. **Proposals are durable.**  Each proposal is a persisted state machine with an idempotency key, so a retried submission returns the same proposal and a restarted worker resumes from the last committed step.  Keys are scoped to the caller, so one user's key can never return another user's proposal, and each key is bound to a fingerprint of the portfolio, request text, and pinned dates: reusing a key with a different request is rejected (HTTP 409) rather than returning the earlier proposal.  The web interface issues a fresh key for every submission.
9. **Point-in-time correctness.**  Holdings and bond analytics carry both a valid-from date and a recorded-at time, so a rerun with an earlier known-as-of date reproduces the original proposal after a later correction.

## Units

Tracking error is annualized and reported in basis points.  Covariance is estimated from daily factor changes and scaled by 252.  Duration is effective duration in years.  Spread duration (years) and duration times spread (years times basis points) are reported separately and are never used interchangeably.  Turnover is one-way: half of the sum of absolute weight changes, which for a self-funded rebalance equals the value bought as a fraction of NAV.  A limit of "turnover under 3%" therefore means 3% of NAV bought and about 3% sold.

**Hand-calculated fixture.**  Three bonds with durations of 2, 6, and 10 years and weights of 0.5, 0.3, and 0.2 give a portfolio duration of 1.0 + 1.8 + 2.0 = 4.8 years.  Against benchmark weights of 0.4, 0.4, and 0.2, with annualized variances of 0.0004, 0.0009, and 0.0016 and no correlation, the active weights are +0.1, -0.1, and 0, so active variance is 0.01 x 0.0004 + 0.01 x 0.0009 = 0.000013 and tracking error is 36.06 bps.  `tests/test_core.py` asserts both figures.

## Repository Layout

| Path | Purpose |
| --- | --- |
| `infra/terraform/` | VPC, RDS PostgreSQL, Cognito, ECS Fargate, ALB, Ollama on EC2, IAM, Secrets Manager, CloudWatch |
| `db/migrations/` | Point-in-time schema, versioned rule sets, proposals, audit log, row-level security, pgvector clauses |
| `src/copilot/data/` | Synthetic universe, FRED loader, seed portfolios, point-in-time repository |
| `src/copilot/risk/` | Factor risk model (key rate durations and DTS by spread bucket) |
| `src/copilot/analytics.py` | Duration, DTS, factor covariance, tracking error |
| `src/copilot/optimizer/` | cvxpy optimization, lot rounding, tested relaxation |
| `src/copilot/compliance/` | Rule-set resolution, deterministic checks, and mandate governance (draft, complete, four-eyes approval) |
| `src/copilot/parsing/` | Typed intent, semantic checks, model client |
| `src/copilot/gateway/` | Policy-aware routing |
| `src/copilot/rag/` | Clause citations and onboarding drafts |
| `src/copilot/workflow/` | Durable proposal state machine and worker |
| `src/copilot/report.py` | Structured report and narrative validator |
| `src/copilot/auth.py`, `devtokens.py` | Cognito token validation; local development tokens |
| `src/copilot/mcp_server/`, `web/` | MCP server over Streamable HTTP; FastAPI service and thin interface |
| `src/copilot/eval/` | Scenarios and the evaluation harness |
| `tests/` | Unit, workflow, boundary, and Postgres contract tests |

## Getting Started

The local stack runs entirely offline.  Without a database URL the service uses the in-memory repository and the stub parser.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest -q
python -m copilot.eval.run_eval              # writes results/eval_results.md

python -m copilot.devtokens --out .dev       # local signing key, jwks.json, user-a, user-b, user-c tokens
DEV_JWKS_FILE=.dev/jwks.json uvicorn copilot.web.app:app --port 8000
```

Open http://localhost:8000 and paste the token from `.dev/user-a.token`.  User A is entitled to portfolio P1 and User B to P2.  User C is a compliance reviewer who approves mandate rule sets for both portfolios but holds no portfolio entitlement.  Rule sets are drafted with `POST /portfolios/{id}/rule-sets` and approved with `POST /rule-sets/{id}/approve`.

To run against PostgreSQL and the local model:

```bash
docker compose up -d                         # PostgreSQL with pgvector (migrations applied on first start), and Ollama
docker compose exec ollama ollama pull qwen2.5:7b-instruct
export DATABASE_URL=postgresql://copilot:copilot_dev_only@localhost:5432/copilot
python -m copilot.data.load_fred             # Treasury yields from FRED
python -m copilot.data.seed                  # synthetic universe, portfolios, rule sets
python -m copilot.data.seed --with-clauses   # also embeds mandate clauses with Titan (needs AWS credentials)
TEST_DATABASE_URL=$DATABASE_URL pytest -q    # adds the Postgres and row-level security contracts
```

## Running the Demonstration

The page shows the governing rule set with citations, the interpreted request for approval, the before-and-after report, the rounded trade list, any warnings, breaches, or relaxation, and the audit trail.

| Segment | How to run it |
| --- | --- |
| Rebalance | Sign in as User A, choose **Show governing rule set**, then **Propose** and **Approve intent** with the default request. |
| Rounding breach | Start with the scenario loaded: locally `COPILOT_SCENARIO=rounding_breach`, or `python -m copilot.data.seed --scenario rounding_breach` into a fresh database.  The same request is blocked after lot rounding, citing IPS 4.2. |
| Sector cap | `COPILOT_SCENARIO=sector_cap` (or `--scenario sector_cap`).  IPS 4.4 caps Treasuries at 24.5%; the request is met by different trades. |
| Boundary | Use User B's token: User A's proposal is refused from the page and from an MCP client. |
| Recovery | Start with `COPILOT_DEMO_CRASH_AFTER_APPROVAL=1`.  **Approve intent** is interrupted once, right after the approval is saved; **Resume** completes the same proposal.  The audit trail shows the approval once, then the interruption and the resume.  With PostgreSQL, the worker resumes it without the button. |

A scenario changes seeded rows, so the seed script loads it only into an empty database.  The demonstration settings are for local or demo environments and are never set in Terraform.

## Deployment

These steps require the owner's AWS account and are not automated by this repository.

1. Enable access to the chosen Bedrock model (and Titan Text Embeddings V2) in the target region.
2. Copy `infra/terraform/terraform.tfvars.example` to `terraform.tfvars` and set `allowed_cidrs`, `bedrock_model_arns`, and `external_model`.
3. Run `terraform init` and `terraform apply`, then push the container image to the ECR repository in the outputs.
4. Apply the migrations and run the seed and FRED loaders against the RDS endpoint.
5. Create two Cognito users and add their `sub` values to `app_user` and `entitlement` (one per portfolio).
6. Run `python -m copilot.eval.run_eval --live` and record the results.

The ALB listens on HTTP for the demonstration; an ACM certificate and an HTTPS listener are required before any real use.

## Deployment Checklist

All of the code is complete.  What remains is a single deployment session in the owner's AWS account, followed by the live evaluation and the video.

| Step | Action | Confirms |
| --- | --- | --- |
| 1 | Review the Terraform and CI configuration, then run `terraform apply` | Network, database, identity, compute, and logging are in place |
| 2 | Build the container image and push it to ECR | The api and worker services start and `/health` responds |
| 3 | Apply the migrations, then run the FRED loader and the seed with `--with-clauses` | Point-in-time holdings, rule sets, and embedded mandate clauses are loaded |
| 4 | Create the two Cognito users and their entitlements | Sign-in, row-level security, and the MCP boundary work end to end |
| 5 | Submit the demonstration request through the web interface and through MCP | Parsing, routing, optimization, compliance, and the narrative work against Ollama and Bedrock |
| 6 | Run `python -m copilot.eval.run_eval --live` and record the results above | Live parsing accuracy, routing, and latency against the deployed system |
| 7 | Push the repository to GitHub and record the five-minute video | CI passes, including `terraform validate` |
