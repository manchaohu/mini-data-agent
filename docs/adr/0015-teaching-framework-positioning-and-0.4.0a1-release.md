# ADR-0015 — Teaching-framework positioning and the 0.4.0a1 public preview

Status: Accepted by owner, 2026-12-08. Product and release decision. It does not change any historical verdict.

## Context

- The evidence so far favors deterministic governed tools over autonomous model control. Workflow mode passed P4 9/9 with zero model calls; P3 autonomous scored 1/5; MDA-03 (unmerged at the time of this ADR) observed model value mainly in drafting rules and metrics from a written description.
- E1–E9 in the release checklist (internal record, not published) had been open since 2026-12-01. The ChatGPT dispositions are in CHATGPT_E1_E9_DISPOSITIONS.md (internal record, not published).
- On 2026-12-08 the owner stated two main purposes for the project. The first is an open-source framework that is reasonably general and borrows design ideas from established open-source frameworks. The second is teaching and demonstration.

## Decision

### 1. Positioning

Mini Data Agent is a **small, open-source Data Agent reference framework for teaching and demonstration**. Each mechanism stays small, readable and runnable on its own, and each one can be shown both working and switched off: gateway, policy, evidence, candidate versus confirmed semantics, execution modes, MCP and the apps.

- It is not a production BI platform and not an autonomous analyst.
- The model drafts and the operator confirms.
- Generality grows through explicit extension points and a wider kernel, in that order, and only with the existing guard and counterexample discipline.
- Design ideas from other open-source frameworks may be imitated after a license check. Code under strong copyleft licenses (for example AGPL) is not copied.

### 2. Release decisions (owner, 2026-12-08)

| ID | Decision |
|---|---|
| E1 | Apache-2.0 is activated: `LICENSE` (official text, sha256 `cfc7749b…3d30`), `NOTICE` and the PEP 639 metadata. |
| E6 | The owner confirms holding the right to license all included contributions, including AI-assisted ones, under Apache-2.0, with no employer or third-party claim. Recorded from the owner's message of 2026-12-08 ("按推荐", replying to that exact statement). |
| E7 | Version `0.4.0a1`. |
| E4/E5 | The public repository is a new, sanitized, single-branch export built from an allowlist by an internal export script. The private engineering repository is renamed and keeps its full history, PRs, branches and review evidence. The public repository takes the name `mini-data-agent`. No history is rewritten. |
| E2 | The owner runs the exact-value scan locally on the final export, with values on stdin. Kiro does not hold the values. Counts and paths are archived, never values. |
| E9 | One independent review of the release candidate before the public switch. Its verdict is not by itself an authorization to publish; the owner gives the final go. |
| PyPI | Not part of 0.4.0a1. A GitHub release with sdist and wheel (sha256 recorded) is enough for a preview. |

### 3. Carried unchanged into the public docs

- P2 limited integration.
- P3 autonomous NOT ACCEPTED (1/5).
- **P4 strict NOT ACCEPTED (15/18)**. The P4 tasks are exposed and are not a blind test.
- Single-provider and synthetic-data bounds.
- No production security, sandbox or prompt-injection immunity claim.

## Consequences

- After the rename, absolute links to `github.com/manchaohu/mini-data-agent/...` inside the internal repository's documents and PR comments resolve to the public repository. One internal commit after the rename updates the tracked documents to the new internal name; PR comments on GitHub are left as they are.
- The public tree has no `docs/implementation`, `docs/p4`, `docs/research`, `docs/reviews`, agent handoffs or `.kiro/`. Links to them are rewritten to plain text marked as internal records. A short [EVALUATION.md](../EVALUATION.md) carries the verdicts.
- The next stage is framework generalization and a teaching track (extension points, kernel expressiveness, runnable tutorials with guard-off contrasts). It gets its own stage SDD.
