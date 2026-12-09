# ADR-0008 — Task-bound execution modes (P3-H)

Status: proposed implementation candidate, 2026-11-29. Owner authorized preparation and local Kiro implementation, not integration. Preserve main, PR #3, and its strict historical NOT ACCEPTED verdict.

## Evidence
Code baseline 0bd3d51b9a536124cde4fda946e6483f8fdab0d9: independently reported 153 passing tests; real suite L31–L35 passed only L33. Archive baseline 5df95372d9ac2d08d59e3570c624884cd13a0f45 differs only by the report P3_LIVE_ACCEPTANCE_0bd3d51.md (internal record, not published).
L31 omitted relationship inspection and cited wrong evidence kinds; L32/L34 never dispatched compute_metric after reading the confirmed catalog; L35 collected profile evidence but retyped claims and echoed permitted untrusted text in limitations. No reported hidden-table access. This demonstrates a delivery/orchestration gap under this provider and budget, not general proof that autonomous agents cannot work. No reported evidence of a wrong certified metric calculation.

## Decision
Three explicit execution modes, shared controls:
- autonomous: retain P2/P3 behavior and model action loop; historical comparison/control.
- workflow: operator-defined finite task contract determines mandatory steps and terminal outcome; no model needed. Initial scope: named metric ID/version only. No fabricated model calls or model-based success claims.
- hybrid: deterministic collection, coverage and result assembly for finite profile/candidate tasks; model chooses candidate hypotheses (including relationship endpoints) or interprets already verified observations. The model may not certify a metric, set permissions, mutate configuration, or set terminal success. Real provider call and actual evidence exposure required where claimed.

Routing is operator explicit, not inferred by keywords; task-kind and mode incompatibility fails before side effects. Preserve legacy default. Every data operation uses the existing task/session/gateway/worker/budget/evidence/policy/snapshot. No separate privileged SQL executor. No hidden fallback from autonomous failure. A task-bound plan may specify steps, never gold answers, hidden relation names or model-generated authority. Keep data text untrusted; fixed typed limitations for orchestrated outcomes; optional model interpretation separate, non-authoritative and sanitized.

Do not rewrite the runtime, change SQL allowlist or add a graph framework. Do not broaden P3 metric grammar. P4 blind generalization remains separate.

## Consequences
New H gates evaluate different execution contracts, not retroactive L31–L35 passes. Run baseline and candidate using comparable tasks and original limits; distinguish zero-model workflow from real-model hybrid and autonomous modes. No guarantee of improvements until measurement. P3-H feature branch from archive baseline, separate PR targeting main (includes P3 unmerged changes); PR #3 remains historical until owner decides integration. No self-merge, no P4.
