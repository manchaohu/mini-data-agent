# ADR-0007: P3 semantic slice implementation choices

Status: Accepted for the P3 vertical slice, 2026-11-29. Records reconciliations made while implementing WI-09 through WI-12 from design head `8ca4a0009bd48a6cd49e3c913be01bff8a4cce79`. Does not change ADR-0005 or the historical P2 verdict NOT ACCEPTED. Does not claim that L31–L35 have been run.

## Context

`P3_SEMANTIC_LAYER.md` v0.4 asks for a versioned semantic catalog, evidence-backed candidates that the model cannot approve, and a deterministic compiler for a narrow additive metric. The existing SQL gate already allows joins, grouped aggregates, and single comparisons. SQLGlot also types `AND`, `OR`, and `NOT` as functions, and the current function check rejects those names. P1 and P2 queries do not need them. Widening the allowlist would be a core policy change.

## Decision

1. Confirmed semantics are an operator JSON document, schema `p3.semantic.1`, sealed with `canonical_hash` over every field except the hash. The file lives in the trusted workspace under a single filename. The hash is an identity, not an approval signature. A document with `proposal_id`, `status=candidate`, raw SQL, a formula, a path, or a hash mismatch is rejected. There is no promotion API. Confirmed entities and relationships carry `evidence_refs: []`; current-snapshot evidence belongs on proposals and metric results, not inside the approved definition.

2. A confirmed measure has at most one typed equality filter. A difference, or a sum across a relationship, uses `measure_refs` in order: the first measure is the parent eligibility population, the second is the child aggregate. The relationship must be `one_to_many`, the parent key must be the relationship's left key, and the units must match. The child is aggregated on the foreign key before the left join, so a sale amount is not repeated once per refund. An empty eligible population is integer zero. Null amounts, null keys, duplicate keys, and orphan settled child rows fail certification. The business total is omitted from the stored result when certification fails.

3. `compute_metric` and `inspect_relationship` compile one statement and send it through `authorize_sql` and the existing worker. One gateway dispatch meters that statement. Rule counts are scalar subqueries in the same statement, so they are visible in the audited SQL rather than hidden behind an unmetered call. If the gate rejects the plan, it is not executed. No AST allowlist was added. `AND` / `NOT` / `IN` were avoided by using a join plus one comparison.

4. P3 task acceptance is explicit (`candidate`, compact `profile`, or `metric` plus metric id and version). The goal text does not select it. P2 goal grammar and profile claim completion are unchanged. Compact profile delivery is opt-in and uses `profile_evidence_ids` plus list/describe coverage. The assembled profile cites evidence and does not copy min/max. `get_semantics` and `compute_metric` are advertised only for metric tasks; `inspect_relationship` and `get_semantics` are advertised for candidate tasks. Calling them on another task is `unknown_tool`.

5. A successful SQL call can still be uncertified. The tool status stays `ok` and the payload has `certified: false` and `value: null`. Task completion is `needs_verification` when the finish cites that result. Policy denial stays `rejected`. Snapshot or config byte changes stay `run_error`. Budget exhaustion keeps earlier evidence ids and clears claims.

6. No runtime dependency was added. The evaluation oracle and scorers live under `tests/evaluation/` and are not imported by `src/`. L31–L35 are not simulated when `MDA_MODEL_API_KEY` is absent.

## Alternatives

Widen `_ALLOWED_FUNCTIONS` so metric SQL can use `AND` and `NOT EXISTS`. That would change the P1 gate and needs its own adversarial tests. The slice does not need it. Put expected totals in the commerce manifest. That would put the oracle next to the runtime. Auto-promote a candidate whose counts are unique. That would collapse the operator approval boundary ADR-0006 requires.

## Review correction (same ADR, after 290e66e)

A concentrated review of `290e66e` required one batch. It does not widen the SQL gate or change the compiler's arithmetic.

1. Candidate and metric finish schemas now publish the same fields the parser requires, including kind-dependent proposal fields, with placeholder examples. `submit_action` for a P3 task publishes concise argument keys for the tools in that task. The default P2 schema is unchanged.
2. A candidate finish must cover every listed asset with one unverified grain hypothesis and one key, plus one relationship when two or more assets are listed. Grain text is a hypothesis, not a confirmed meaning. Relationship cardinality uses matched-key multiplicity. Nulls and unmatched duplicates do not create a positive cardinality when nothing matched.
3. The operator config is read once at bind. The SHA-256 of those bytes is the file identity, and the same bytes are parsed.
4. Independent scorers parse the result objects and check identity, coverage, rules, and foreign evidence. They still do not import the compiler.

## Consequences

Reviewers can rerun S01–S12 without a model key. A scripted metric completion is not L32. Real demonstrations stay in `docs/implementation/P3_LIVE_HANDOFF.md` until an authorized local run.
