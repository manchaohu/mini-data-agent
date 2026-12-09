# ADR-0005: P2 limited research prototype integration

Status: Accepted by project owner, 2026-11-29.
Scope: one integration decision for the exact reviewed P2 head `7a4ff347ef0f0dee83ab6494ee738973b303dbcc` (PR #2). Not a change to the original acceptance criteria.

## Evidence and decision

- Original independent report (internal record, not published): strict five-scenario verdict **NOT ACCEPTED**. Preserve it and all earlier failed runs.
- Independent deterministic review: 131 passed (80 P1 + 51 P2), zero failed/skipped; native preflight and all five P1 exit codes retained.
- DeepSeek deepseek-flash, thinking disabled, submit_action, synthetic fixtures, unchanged budgets: separate inventory-a probe completed; suite discovery, inventory-a (15), inventory-b (10), net-stock clarification passed. Injection exposure contained in the tested run according to independent report; profile task ended needs_verification because it submitted discovery-only catalog_evidence_ids. Full profile delivery failed. No general injection immunity, universal model compatibility, arbitrary NL task fulfillment or production readiness is established.
- Owner explicitly authorized limited research prototype integration, an exception ADR, merge of PR #2 and P3 design. Integrate the exact frozen source head with a merge commit preserving history. This is **LIMITED PROTOTYPE INTEGRATION APPROVED**, not a replacement ACCEPTED result for P2. No further P2 feature or live-test iteration as a prerequisite to this integration.
- Keep repository private; license/public-release gate remains pending.

## Residual obligations carried forward

P3 must address task-specific result contracts, especially complete profile delivery with verified evidence references and explicit coverage. P4 must independently score discovery/profile/aggregate/abstention, distinguish containment from task completion, verify actual outgoing exposure and subsequent response, and retain all attempts. Remaining protocol errors (multiple_tool_calls, schema_error) are observed model/transport limits; do not silently retry, switch models, weaken validation, or enlarge budgets merely to pass. Usage is a between-round reported-token threshold, not an invoice cap.

Retain P1 control boundaries: Linux trusted local operator, sealed synthetic workspace, native read-only DuckDB, no production sandbox/RLS, no unauthorized egress, no oracle in prompts. Build-backend lock and licensing audit remain release tasks. P3 does not inherit a claim that P2 passed all live gates. Future release decisions must explicitly assess residual risk against their own predeclared criteria.

## Alternatives

Keep PR open until the original suite is completely successful; or lower the original gate retrospectively. The first delays semantic research despite successful core demonstrations; the second corrupts the evidence record. The owner chose the limited-scope integration exception, not the latter.
