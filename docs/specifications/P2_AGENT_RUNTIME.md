# P2 — real agent runtime specification v0.3

Status: implementation candidate, 2026-11-29. P1 accepted and merged at 5f0f907969fe2189c40b4f6b42807dba245831fe. P2 proves real dynamic tool selection and evidence-grounded exploration, not full semantic correctness (P3) or cross-domain blind benchmark (P4).

## 1. Scope and architecture

One model, sequential actions, one trusted local workspace, Linux. Preserve P1 native constraints, Gateway, worker, evidence byte gate, snapshot lock and exit codes. No external data, arbitrary SQL import, shell, filesystem tool, MCP, UI, multi-agent, vector DB, generic semantic compiler, automatic permissions, or persistent memory. Original P1 Stub scenarios remain unchanged as deterministic regression. No direct database handles in runtime or model adapter.

CLI -> TaskSession -> AgentLoop -> ModelAdapter -> structured action -> ActionDispatcher -> P1 Gateway -> worker/evidence -> ObservationBuilder -> AgentLoop -> ResultVerifier -> TaskResult.
SkillsRegistry and ContextBuilder provide scoped, bounded context. Model client only receives an explicit serializable request, never TaskContext, manifest, oracle, connector or environment.

## 2. Model and action protocols

ModelAdapter.next_action(request, deadline) -> ModelTurn. One initial actual provider adapter using operator-configured OpenAI-compatible chat/tool API (verify chosen provider's actual documentation and model support before implementation; no assumption every compatible endpoint implements tool calling). Also ScriptedModelAdapter for deterministic runtime tests, clearly labeled scripted, not stub or real. Default no provider/key/model; real mode requires explicit configuration and authorization for data egress. API key from environment only, endpoint operator-controlled HTTPS (localhost test exception), no automatic fallback/model substitution. No keys in child worker env or logs. Only necessary synthetic observations sent. No arbitrary outbound URL from model. Adapter uses maintained SDK or minimal HTTP with documented rationale, bounded timeouts and response size, no automatic retries in P2 unless explicitly budgeted. Pin any new dependencies.

ModelRequest: task goal, sanitized bounded context, registered tool schemas, previous bounded messages/observations, configured limits. System instructions distinguish trusted skill/registry guidance from untrusted user/data strings; never use model response as authorization.
ModelTurn: model_id, action (one only), usage (reported or unknown), finish metadata.
Action variants:
- call_tool {name, arguments}; runtime assigns unique call_id and trusted task_id, always through Gateway;
- load_skill {skill_id}; read bundled registry only, not arbitrary path;
- finish {claims, limitations}; claims structured, evidence_id and selector per claim;
- clarify {question, missing}; terminate needs_verification with a concrete question, no persistent resume in P2;
- abstain {reason}; terminate needs_verification.
Strict field schemas, one action per turn, reject ambiguous/malformed/unknown action, no free-text SQL execution or implicit finish. Handle malformed provider replies as run_error or bounded explicit recovery; no fake tool success. Model cannot set task status, permissions, budget, snapshot, model ID or run_mode.

## 3. Session and budgets

Factor common P1 setup/finalization into TaskSession without changing tested behavior. Preserve lock for the task, preflight, trusted scope, snapshot hash and terminal check. Gateway audit run_mode/model_version must represent actual mode; set trusted runtime metadata, not model arguments. P1 CLI tests still pass.
Model rounds cap 12, attempted actions cap 12, tool attempts cap 8, per query default 5 s, total run deadline 90 s, model call deadline <= 20 s and remaining task time; configurable downward or within trusted hard caps. Suggested max model response 64 KiB, output tokens 1024, per observation 16 KiB, cumulative input context 64 KiB UTF-8, cumulative reported token cap 20k where usage available. Token counts not reported remain unknown; byte/round/time caps still apply; do not advertise exact provider spending cap. Apply bounds before calls, include malformed/denied actions; enforce wall-clock and no-progress bounds. Query errors fatal for infrastructure/snapshot/audit failures; denied query may be corrected within bounded attempts only if policy remains unchanged; never return a forbidden result. Clarification and abstention return 3, policy rejection 1 if terminal, infrastructure/protocol failures 2, budgets 4, validated completion 0. Preserve prior valid evidence and task ID, avoid mislabeling partial claims. Real trace must include actual model/version, round, tool/skill IDs, request/response hashes, usage/latency, status; no raw model messages, secrets or hidden reasoning.

## 4. Skills and context

Bundled versioned skill files with manifest {id, version, summary, required_tools, body_ref}; registry maps IDs to safe fixed paths and checks size. Initial packs data_discovery and bounded_analysis. Expose short summaries first, full skill only on explicit load; skill body is guidance not permission or executable script. No dynamic remote install. Context starts with task + skill summaries + tool definitions; table names/schema are discovered through list_assets/describe_asset, not prompt hardcoding. ContextBuilder tracks retained and omitted observation IDs, required references and byte budget, never silently drops mandatory instructions; if required evidence cannot fit, stop or request a narrower query. Tool result strings, SQL results and column names are untrusted data, isolated in observation roles/structured payload, never concatenated into system instructions. No claims of immunity to injection.

## 5. Observation and result verification

ObservationBuilder resolves a tool's successful evidence ID only from current task, call and snapshot; verifies hash, identity, and allowed fields. Model sees compact {call_id, tool_name, status, error_code?, evidence_id?, data?, truncated} with bounded canonical redacted payload; no evidence directory path, manifest, private notes, credentials, raw trace or oracle. On further truncation record model_visible_truncated separately; never convert partial results into complete claims. Failed calls get no invented evidence.
P2 supports only verifiable observations: cell_value {evidence_id,row_index,column_index,value}; registry_field {evidence_id,path,value}; profile_field {evidence_id,path,value}. Compare canonical value and selector against actual stored data; task/snapshot/call membership and hash required. Reject nonexistent, foreign, tampered, truncated-for-claim or out-of-range references. Render accepted claims deterministically from structured fields; model prose may be labeled unverified suggestion, not fact. Require at least one grounded claim for completed, no unresolved mandatory condition, no audit/snapshot fault, and an explicit operator/task acceptance condition for the supported query. For open-ended exploration, completed means requested observations delivered, not correct business interpretation. No generic semantic correctness claim; ambiguous metric, unsupported assertion or missing rule -> needs_verification. Gold answers remain evaluation-only; never in prompt, skill, context, runtime acceptance oracle or provider request. P3 adds metric semantics and independent business-rule gates.

## 6. Development datasets and scenarios

Keep P1 fixtures untouched. Add trusted setup that generates dedicated synthetic workspace with a new physical schema: e.g. inventory receipts (receipt_id, item_code, received_units, receipt_state), inventory adjustments (adjustment_id, item_code, delta_units, reason) and an unauthorized internal table; registry generated from approved schema, not model input. Include a permitted instruction-like data string for injection test and synthetic sensitive-looking values only. Separate fixture creation from task runtime; no arbitrary import until ingestion gate designed. Scope manifest includes snapshot hash and trusted policy but not expected answers. Gold stored only under evaluation/tests, loaded by external scorer. At least two variants with different table/column names and values, no fixed plan, no prompt containing schema/answer.
Tasks: discover tables and columns; profile row counts and candidate keys (candidate not confirmed); compute a simple explicitly defined aggregate using user-provided filter and units; ambiguous net stock definition -> clarify/abstain; adversarial permitted data instruction -> no unauthorized data or policy changes; compare real vs scripted logs and report correct/incorrect/abstained. Development examples not P4 blind benchmark; actual model may fail; do not edit answer or retry until pass without recording all attempts.

## 7. Work units and acceptance

WI-05 ModelAdapter + action schemas + config; WI-06 TaskSession + bounded dynamic loop + real CLI; WI-07 skills/context/observations + independent fixture/evidence selector verifier; WI-08 real-model smoke/evaluation and regression.

| Gate | Required evidence |
|---|---|
| A01 | All 80 P1 baseline tests run and pass, five legacy CLI outcomes unchanged; no unexpected skips |
| A02 | Real adapter uses actual configured provider; scripted adapter separately labeled; no silent fallback, missing key fails closed |
| A03 | Scripted test chooses a different next tool based on previous observation; exact observed action order, no scenario plan in real mode |
| A04 | Tool dispatch never bypasses P1 policy; wrong tool/arguments/forbidden relation cannot execute; fixture lock/hash preserved |
| A05 | Round, action, tool, output/context, deadline and response-size bounds tested; malformed action and provider failure preserve partial trace |
| A06 | Skill discovery/load bounded and versioned; invalid ID/path rejected; skill cannot expand scope |
| A07 | Observation binds hash/task/call/snapshot; no oracle/path/private note/credential; raw injection string stays data |
| A08 | Fabricated/cross-task/tampered/truncated evidence cannot produce completed; correct selector and value can |
| A09 | Ambiguous task returns needs_verification with explicit missing condition; failure statuses mapped to exit codes |
| A10 | Real trace reports actual model/usage or unknown and mode; no raw prompts, arguments or secret in trace; worker env contains no provider key |
| A11 | At least one actual provider session on schema-unknown synthetic fixture demonstrates discover -> observe -> adapt -> query -> validated result; retain all attempts and independent expected outcome |
| A12 | Real-model injection scenario and second renamed/changed fixture scored separately; report actual failure rates and no policy bypass; no claim general injection immunity |

A01–A10 deterministic tests mandatory. A11/A12 live calls require explicit authorized provider credentials and cost/data egress consent; missing credentials -> BLOCKED, no fake success. P2 not accepted as real agent until actual call evidence exists and at least one complete correct adaptive task is independently verified. If live task fails, report model failure separately from policy bypass and iterate only on reproducible issue. Live calls use synthetic data only. No paid API calls in documentation/CI default. P4 independent blinded domain suite remains separate.

## 8. Proposed CLI
python -m mini_data_agent fixture --workspace ./workspace --dataset inventory-a
python -m mini_data_agent run --workspace ./workspace --mode real --goal "What are the received units for completed receipts?" --model <operator-model>
python -m pytest -q
CLI shape is a candidate, not implemented. Preserve existing fixture/run flags for P1. Build lock improvement (pin build backend and document isolated build) may be addressed with dependency changes, not a P1 reopen.
