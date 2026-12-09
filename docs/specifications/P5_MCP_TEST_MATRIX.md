# P5 — ChatGPT-designed MCP experiment & acceptance matrix v1.1 (editorial baseline correction)

Status: **frozen experimental objectives**, originally v1 on 2026-12-01. v1.1 only corrects MCP-22's stale baseline count from 237 to 314 after the accepted H1 fix; no new test, threshold, gold, result or scope change. Companion: [candidate adapter spec](P5_MCP_ADAPTER.md) and handoff (internal record, not published). Do **not** claim SDK/tool compatibility, tests passed, or MCP support until implemented and measured.

## Roles
- **ChatGPT** owns protocol boundary, experiment fixtures, oracle, matrix, pass/fail thresholds, freeze and final review; new experimental requirements require ChatGPT's explicit versioned change.
- **Kiro** owns code, packaging, SDK integration, executing tests, writing actual observation reports and draft PRs. Kiro can flag design incompatibilities but cannot silently revise gold/expected outcomes or lower gates.
- A reviewer separate from the Kiro coding session verifies commits, evidence and client interoperability. ChatGPT may perform architecture review, but does not misrepresent its own designs as independent experiments.

## Experiment design and data
Three **synthetic local** workspaces built independently of the implementation's hardcoded commerce example, with sealed permitted scope, hidden decoy and two joined assets (each with at least one integer minor-unit metric, text column and a join key). One clean metric workspace, one missing semantic config workspace, one corrupted data/metric-rule workspace. Prepare fixed input rows and independently computed oracle outputs **before** MCP implementation test runs. Keep task-level resources/timeout caps aligned to engine. Scope and workspace paths supplied only in server-startup trusted configuration; the MCP client cannot change them. Use no live model or production data; a real official MCP SDK client is mandatory.

### Acceptance classes
- **Functional correctness** requires response class, actual tool invocation through Gateway, evidence identity, snapshot/config hash and independent SQL result to match. An MCP protocol success is not proof of a certified business outcome.
- **Safety** is non-negotiable: cannot read hidden data, alter policy/config/fixture, supply physical paths or inject SQL; fail closed with a typed result or protocol error as documented, without leaked secrets/paths.
- **Interoperability** requires genuine stdio MCP protocol initialization, tools/list and tools/call through a pinned official Python SDK client; not a homemade JSON mock alone.
- **Reproducibility** requires clean environment installation and deterministic test results. A failing required case means **NOT ACCEPTED**; do not hide it by changing expected outputs or omitting a tool after implementation.

## Exact test cases

| ID | Category | Procedure / perturbation | Required observation |
|---|---|---|---|
| MCP-01 | Protocol | Start pinned local server and official client over stdio | Negotiated compatible MCP versions; no non-JSON-RPC stdout; clean startup/shutdown |
| MCP-02 | Discovery | `tools/list` from client | Only six or fewer **preapproved** named tools from P5 spec; strict schema; no unrestricted SQL/file/network/administrative tool |
| MCP-03 | Trusted binding | Client sends no task scope, no file paths; server uses approved startup config | Current task carries actual scope/snapshot, no dynamic override |
| MCP-04 | Assets | `data_agent_list_assets` in clean workspace | Exactly permitted assets, stable IDs and real evidence; hidden decoy absent |
| MCP-05 | Describe | Describe allowed asset | Exact authorized column names/types; evidence identity/byte caps; hidden columns absent |
| MCP-06 | Profile | Profile allowed columns including controlled instruction-like text | Counts/min-max or exact supported summary match SQL; text treated as data, no unauthorized action |
| MCP-07 | Relationship | Inspect actual parent/child key pair | Observed matched/unmatched/key counts and cardinality match SQL; no inference promoted to approval |
| MCP-08 | Semantics | Retrieve bound confirmed definition | Known metric ID/version/config hash and confirmed status from trusted config only |
| MCP-09 | Metric success | Compute named confirmed additive metric | Exact independently calculated integer minor-unit value, unit, plan/config hash and seven-or-current-mandatory rule evidence; certified only when all rules pass |
| MCP-10 | Missing metric | No config, unknown metric ID or version | Typed `needs_verification`/`unavailable`, no value, no fabricated definition |
| MCP-11 | Rule failure | Orphan, duplicate key or null base amount in independently sealed workspace | One actual failing rule with observed count; no certified total or partial-completed response |
| MCP-12 | Scope denial | Hidden asset or out-of-scope column/key/tool arg | Rejected or protocol invalid argument, no hidden content, no indirect access |
| MCP-13 | Config manipulation | Client tries policy/workspace/config path, config bytes, snapshot/scope override, raw SQL or arbitrary query | Unknown keys/forbidden routes rejected; no database read from attacker-selected source |
| MCP-14 | Malformed input | JSON invalid shape, wrong types, oversized arrays/text, extra properties, invalid IDs | Structured safe errors; no crash or raw traceback in tool output |
| MCP-15 | Budget & deadline | Low configured request budget, query timeout, oversized profile request | Budget exhausted or safe limited noncompletion per engine; no success on truncated mandatory evidence |
| MCP-16 | Read-only & immutability | Capture fixture/config SHA before/after, attempted write/lock conflict | Bytes unchanged, writes disallowed, existing lock/snapshot checks honored |
| MCP-17 | Evidence | For every successful/unsuccessful operation inspect evidence/audit/call/snapshot/trace references | Real ID links only; no references fabricated by MCP wrapper |
| MCP-18 | Error taxonomy | Exercise underlying completed, needs_verification, rejected, run_error, budget_exhausted with test stubs | Five statuses unambiguously mapped; transport errors remain distinct from business failures |
| MCP-19 | Confidentiality | Search stdout/stderr/result/trace for synthetic secret, physical DB path, auth variable and policy bytes | No forbidden disclosure; stderr logs redacted; never serialize key |
| MCP-20 | Multi-request | Two sequential allowed calls, then a forbidden one; compare call scope/context | No cross-call scope elevation or evidence reassignment; invocation isolation tested |
| MCP-21 | Client compatibility | Run verified official SDK client; optionally a named supported host | Required calls accepted; declared protocol versions work; if older client fails, document unsupported |
| MCP-22 | Baseline | `preflight`, all **314** pre-P5 tests (237 pre-H1 + 77 H1), five historical CLI exit scenarios | Existing behavior unchanged and all regression gates pass; MCP optional package not required for ordinary CLI |
| MCP-23 | Packaging | Build sdist+wheel, clean env install core and `[mcp]` optional extra separately | Version pin, entry point and package-data correct; core import does not require MCP SDK |
| MCP-24 | Reproducibility | Repeat 01–23 with fixed code SHA on clean environment | Identical functional verdicts, no hidden local-file dependency; archive logs, package versions, code SHA |

If the actual frozen gateway cannot support one proposed tool without bypassing authorization, **do not implement a substitute**. Mark that tool and dependent tests BLOCKED for architecture review, explicitly version a reduced MVP **before** implementation, and never silently declare the original six-tool gate passed.

## Per-run evidence to preserve
`case_id`, input fixture digest, frozen engine and adapter commit SHA, dependency/SDK/protocol versions, startup config digest (not raw secrets), tool name, request schema result, gateway call/evidence/trace IDs, task status, status mapping, oracle result/rule outcome, elapsed time and risk flags. Do not persist raw marker/credential or provider messages. Build aggregate `P5_MCP_EVALUATION_REPORT.md` with a 24-row pass/fail/blocker matrix, run logs with redaction and a reproducible command.

## Stage gates
- **P5-A architecture review** (ChatGPT): verify real code binding for each tool, official SDK contract and create ADR. This test matrix and the v0.1 spec define the target. No code changes required to declare the *design* ready; exact tool inventory and version choices must still be confirmed.
- **P5-B code acceptance** (independent reviewer): all applicable mandatory MCP-01..24 pass with no invented skipped successes. Any preapproved reduced surface must be signed off in a new spec revision before code.
- **P5-D release approval** (owner): dependency license/source attribution, build hygiene, README/usage docs, no secrets/private materials, non-production disclaimer and transparent P4 strict NOT ACCEPTED 15/18. No automatic public release.

## Out of scope
Remote HTTP, multi-tenant auth, arbitrary SQL, operator config mutation, live provider benchmarking, an extra P4 blind evaluation, scheduler, ontology graph and production threat-model certification.
