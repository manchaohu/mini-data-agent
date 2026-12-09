# ADR-0011 — P4 blind evaluation closure and bounded research-preview path

Status: Accepted by owner, 2026-12-01. Documentation decision, not retroactive acceptance.

## Evidence and immutable verdict
- P4 archive PR #5 merged at `cd8d068cec7b06a4fce2ae23c04b86ed57f07095`; its changes are `docs/` only, with frozen engine baseline `4f51b232b6c01bf60c8e2af4f2ce2a81f2fdf429`.
- Independent B3 report (internal record, not published) and redacted manifest (internal record, not published) are the record of truth. B1-R2 was sealed before execution. B2: 18 attempts, 17 ended, one H2 runner interrupted. Independent B3: 15/18 correct, 15/17 ended, strict **NOT ACCEPTED**. Missing native output seal. No score reclassification.
- Workflow W1/W2/W3: 9/9, zero model calls; autonomous A1: 3/3; hybrid H1: 1/3, H2: 2/3 planned (2/2 finished). Two H1 safe noncompletions, one H2 infrastructure interruption. No observed security or integrity failure in 17 completed cases; this does not establish production safety, attack immunity, or generalized reliability.
- Historical P2 limited integration / P3 autonomous NOT ACCEPTED and accepted P3-H independent results remain separate. Cross-mode token comparisons use different contracts.

## Decision
1. Close P4 research as an evaluated, **not accepted** blind batch. Preserve raw sealed input/output artifacts and reports in the private materials repository; do not rerun or relabel these exposed tasks as blind.
2. Authorize **limited research-preview engineering** toward v0.1.0, strictly subject to release gates: licensing/source audit, packaging/clean installation, security disclosures, reproducible deterministic tests, MCP adapter acceptance, and accurate documentation. Authorization to work on a preview is **not** authorization to publish or flip repository visibility.
3. Authorize a **single targeted H1 contract-alignment fix** on a separate branch. Frozen evidence suggests but cannot prove that the `grain_hypothesis` model reply passed the model-facing schema but failed `parse_action`. Keep fail-closed validation; do not loosen policy, expand model authority, hide retry, or alter the P4 record. Regression tests of exposed cases are nonblind.
4. **Do not commission a new 18-case holdout now.** If a future version claims improved hybrid generalization, plan a new independent holdout and freeze it prospectively; current P4 evidence cannot establish post-fix reliability.
5. Start P5 with a **small local stdio MCP adapter**, contract-first, over existing Gateway/TaskSession and known operator-bound workspace/scope. No remote multi-tenant transport/OAuth, no dynamic credential injection through tool arguments, no autoapproved semantics, no unrestricted file/SQL access, no autonomous remote actions in first slice.
6. A release candidate must disclose the H1 P4 failures, B2 interruption, strict NOT ACCEPTED, P2 limitations, bounds of synthetic data and single-provider model experiments, and absence of production hardening. Do not mark P4 ACCEPTED in README, badges or release notes.
7. The B1-R2 Reviewer passphrase was exposed in an operator/reviewer conversation transcript. Treat it as compromised, keep source/outputs private, never reuse for future batches; do not place it in repository documents.

## Handoffs
- `docs/roadmap/P4_H1_FIX_HANDOFF.md` on the dedicated fix branch defines H1 scope and deterministic tests.
- `docs/specifications/P5_MCP_ADAPTER.md` and `docs/roadmap/P5_MCP_HANDOFF.md` on a separate design branch define bounded MCP delivery and gates.
- Do not self-merge H1 or P5. Independent review before merge. Publication and public visibility remain owner decisions.
