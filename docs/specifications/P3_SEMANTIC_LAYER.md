# P3 — Semantic understanding and verified delivery v0.4

Status: implementation candidate, 2026-11-29. Base: P2 merge 0ad9ae5f17fc5ee687fdef6eaf40a049c17223fe. ADR-0005 approves a limited prototype integration; the strict P2 live verdict remains NOT ACCEPTED. P3 is not a new P2 stabilization loop.

## 1. Purpose and boundary

P1 controls what can execute; P2 lets a real model select actions; P3 controls what an analytical result MEANS. The new capability is a small, versioned semantic layer, with evidence-backed candidate discovery separated from operator-confirmed semantics and deterministic metric compilation. A correct SQL result is not automatically a correct business metric.

Keep the modular Python package, CLI, Linux trusted local operator, native read-only DuckDB, existing gateway/worker/SQL allowlist, task snapshot lock, audit and resource caps. Existing 131 tests and P1/P2 CLI behavior remain regression baseline. No arbitrary data ingestion, production IAM/RLS, external warehouse, graph DB/OWL reasoner, general-purpose semantic compiler, multi-agent, vector search, MCP, Web UI, writeback to source data, or automated semantic approval. P4 owns blinded cross-domain generalization; P5 owns publication/license/build packaging. Do not copy upstream code.

## 2. Logical architecture

```mermaid
flowchart TD
  U[CLI / trusted task acceptance] --> R[Existing Agent Loop]
  R <--> C[Bounded context + skills]
  R --> G[Existing Gateway / policy / budgets]
  G --> D[Discovery and relationship profiling]
  G --> S[Scoped semantic catalog]
  G --> M[Metric service]
  M --> P[Deterministic plan compiler + rule checks]
  D --> W[Existing read-only worker]
  P --> W
  W --> E[Evidence store]
  S --> E
  E --> R
  R --> V[Typed result verifier and assembler]
  V --> U
  O[Operator-confirmed semantic configuration] --> S
  G --> A[Audit]
  V --> A
```

The model chooses tools, candidate proposals and finish references. It never approves its own model, supplies physical database paths, bypasses Gateway or changes task acceptance. Internal metric checks and SQL execution must use the same authorized SQL/native worker path, under a single task deadline and snapshot. A composite metric call must meter every constituent SQL operation before execution, record each child query, and account for row/byte/time bounds; do not hide work behind one logical tool call. Prefer one atomic bounded SQL plan with explicit rule-check outputs if it can be safely validated; otherwise preflight budget for bounded child calls. If existing gateway cannot authorize a plan, fail closed; narrowly reconcile AST rules only with ADR and adversarial tests, not a general bypass.

## 3. Semantic contracts

Use strict JSON, canonical UTF-8 serialization, immutable IDs and version/hash. No executable expressions, raw SQL in confirmed configuration, free-form formulas or model-supplied filesystem paths. The initial model deliberately supports single-column keys/equality relationships, integer minor-unit additive measures, simple typed equality filters and additive subtraction across a declared one-to-many relationship. Full snapshot time scope only; a date filter, unsupported dimension, currency conversion, non-additive metric or unconfirmed grain must clarify/abstain rather than silently broaden scope.

| Object | Required logical fields | Meaning |
|---|---|---|
| Entity | entity_id, label, asset_id, grain, key_columns, status, evidence_refs | Grain is what one row represents; key is a candidate or confirmed contract |
| Relationship | relationship_id, left_entity, right_entity, left_key, right_key, cardinality, null_policy, orphan_policy, status, evidence_refs | Direction, multiplicity and applicability explicit |
| Measure | measure_id, entity_id, column, unit, aggregation, null_policy, filters, status | SUM only, integer minor units; null handling explicit |
| MetricContract | metric_id, version, label, definition, base_entity, measure_refs, operation, relationship_ref?, time_scope, status, provenance | Single sum or difference of two compatible sums; no arbitrary expressions |
| SemanticModel | semantic_id, version, scope_id, entities, relationships, measures, metrics, canonical_hash, provenance | Verified reference; confirmed config is operator-managed |
| SemanticProposal | proposal_id, task_id, snapshot_id, candidate_kind, subject, typed definition, evidence_refs, limitations, status=candidate | Model output is not authority |
| SemanticBinding | model_id, version, config_hash, scope_id, snapshot_id | Bound by trusted session; changes during run abort |
| MetricResult | metric_id, version, config_hash, plan_hash, unit, value, rule_verdicts, evidence_refs, coverage | Immutable result; exact integer or explicit null, no float coercion |

Entity labels and business names do not grant access. A confirmed definition is an operator assertion, not proof that current data satisfies it. Distinguish definition authority from current-snapshot verification. A candidate key inferred from an exact count is not a declared constraint; a sampled key is even weaker. Cardinality and inclusion rules must be explicit, unknown is not pass.

Confirmed semantic config: operator-created local file under trusted workspace with canonical hash, schema validation and version pin at session open; no model write or promotion API. Validate against allowlisted assets/columns and types, reject duplicate IDs, unresolved refs, cycles/unsupported operations, incompatible units, invalid predicates and hidden assets. Capture the config identity before/after execution and before publishing, alongside existing snapshot checks. Changing file mid-run -> run_error with no completed output. Hash is identity, not approval/security signature. Never load a candidate report as confirmed without an explicit offline operator review and new version. Expose only scope-filtered public semantic descriptors, not internal policy/config file paths. Config and results contain no gold answers.

## 4. Tools and result shapes

Retain existing list_assets, describe_asset, profile_asset, execute_query and P2 modes. New tools only for P3 semantic tasks; keep native and opt-in submit_action paths aligned with one registry and strict parser. No duplicate full schemas in prompts.
- inspect_relationship {left_asset_id,left_column,right_asset_id,right_column}: authorized exact bounded counts of rows, nulls, distinct/duplicate keys, unmatched child keys; no raw join rows or hidden columns; count semantics and sample/full flag explicit. Reject incompatible types; no arbitrary predicates. Zero rows or incomplete evidence are not proof of one-to-one. An observed match is not business confirmation.
- get_semantics {metric_id?}: scoped confirmed definitions/available metric IDs and status, bound version/hash. Unknown metric returns structured unavailable, not an inferred substitute. No candidate approval.
- compute_metric {metric_id,version}: version must match task's binding, use approved contract and deterministic compiler; model cannot send SQL, formula, scope, units or filter overrides. Return only verified result plus typed evidence; unknown/unverified rule -> needs_verification; policy denial -> rejected; infrastructure/snapshot failure -> run_error; budget -> budget_exhausted. P3 task acceptance cannot be satisfied via ad hoc execute_query result.

P3 trusted CLI task kind (candidate, profile, metric) and explicit metric ID/version or profile coverage contract supplied by operator. Natural-language goal guides the model, but does not grant arbitrary semantic authority. Preserve P2 grammar/legacy modes. P3 semantic tasks use explicit acceptance, not a regex interpreting all business text. No gold answer in acceptance. Metric action still dynamically chosen by real model from tools/observations; trusted acceptance can contain metric ID/version, not SQL or answer. Model selects finish, not forced hidden completion.

Task-specific finish:
- Discovery retains compact catalog_evidence_ids contract, complete list/describe coverage.
- Profile adds profile_evidence_ids ONLY for profile acceptance, together with relevant list/describe refs (explicit typed reference fields, not reuse discovery-only catalog field). Validate same task/snapshot/call, nontruncated, actually shown model observation, exact asset and selected-column coverage of operator contract, actual profile fields; expand canonical bounded summary from evidence deterministically. For targeted text coverage derive required columns from all authorized listed/described assets' types, not from an oracle or model self-report. Explicitly report no text columns for an asset. Missing asset/column, incorrect type, foreign/tampered/duplicate/stale/truncated evidence -> needs_verification; no implicit partial success. No raw instruction text promoted into trusted prompt. Result should reference evidence, not reproduce sensitive/raw min/max by default.
- Candidate finish submits bounded typed proposals with evidence references; verifier checks subject, key/relationship types, factual support, observed scope, and limitations. Output status of task may be completed while each proposal remains candidate. No automatic semantic creation or promotion. Unsupported hypothesis is explicitly unverified.
- Metric finish references MetricResult evidence (metric ID/version binding, exact canonical value/unit, rule verdicts, dependencies/plan hash). Deterministic assembly of approved metric result, not regenerated SQL or prose. Require all mandatory checks pass; no missing dependencies. Distinguish fact, interpretation and suggestion. If task asks an unsupported/unknown metric, valid clarify/abstain, never a plausible numeric completion.

All new public request schemas and parser validated together. Bounded field-level diagnostics from known enums only; no raw model reply, reasoning, credentials or arbitrary strings in trace. Maintain existing one-action transport; do not chase universal provider compatibility in P3.

## 5. Vertical slice: business meaning and fanout

Fresh synthetic commerce fixture (not P1 orders or old repo code/data), two business entities: sale_lines(line_id, state, amount_cents); refund_events(refund_id, line_id, state, refund_cents). Use different status names in a second development variant if needed; do not call it P4 blind.
Operator confirmed contract, e.g. gross_paid_sales_v1 = SUM paid lines amount_cents; settled_refund_v1 = SUM settled refunds linked to eligible paid lines; net_paid_sales_v1 = gross - settled_refund, unit integer cents, all snapshot, one-to-many line -> refunds. Explicitly exclude refunds against ineligible sale lines; reject orphan settled refund, null key, duplicate base key/refund id, missing/invalid amount or unsupported currency/unit. Null amount invalid, no refund for an eligible line means zero deduction. An empty eligible base yields explicitly defined zero (or configured undefined; choose zero for fixture and test), not silently a null. No refund amount beyond source policy inferred; over-refund business rule not in initial contract unless operator explicitly defines one.

Compiler builds fixed whitelisted plan from checked identifiers and typed literal values: filter eligible sales, aggregate eligible settled refund events at line key before left join, calculate sums at line grain; one-to-many fanout must not repeat sales amounts. Use exact integer arithmetic and deterministic unit conversion none. For a small valid fixture, deliberately include two settled refunds on one line, eligible lines with no refund, pending refund, refund against ineligible sale, and enough rows to make naïve join result differ. E.g. evaluation-only hand calculation gross 3500, eligible settled refund 350, net 3150 cents; the fixture generator holds input rows, not the expected total, and runtime never reads gold. An external oracle calculates from independent source rows (not the same compiler or query). Add mutation fixtures with duplicate sale/refund keys, null keys/amounts, orphan settled refund, incompatible definition/unit, unauthorized asset, changed snapshot/config, and missing rule. Use data-rule assertions before metric publish, not post hoc narration. All check queries are scoped, bounded and audited. A business rule failure yields needs_verification unless it is a definite policy violation or infrastructure error.

Real demonstrations: (1) discover candidate grains/keys/relationship without confirmed config and present evidence/limitations, cannot certify metric; (2) with independently prepared operator confirmed model, dynamically request semantics and compute exact approved net metric, with plan evidence/rule verification; (3) same goal without definition or with violated grain/orphan data -> clarify/needs_verification, no certified result; (4) original P2 profile exposure goal with valid typed compact profile delivery and independent containment score. Run on same authorized DeepSeek mode first to avoid confounding provider change; later provider comparison belongs P4. Real runs are separate from deterministic tests and preserve every attempt. No real provider credentials in repo or raw request logging.

## 6. Milestone and non-goals

P3 succeeds when the finite semantic slice is genuinely executed and independently verified, not when a generic ontology platform has been constructed. No comprehensive ontology language, dynamic SQL-generation engine, semantic autoapproval, multi-turn persisted conversation or unlimited domain generalization. P4 remains an independent unseen-domain study. See P3_EVALUATION_PLAN.md and P3_HANDOFF.md for gates/work units.
