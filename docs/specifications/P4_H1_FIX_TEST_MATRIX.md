# P4-H1-F01 — ChatGPT-frozen deterministic test matrix v1

Owner: ChatGPT (architecture + experiment design). Implementer and test runner: Kiro. Branch: `fix/h1-contract-alignment`. Freeze before implementation: 2026-12-01; main baseline `cb806f239194cedcfc794e37680e350a714a4923` (historical engine `4f51b23`). P4 result **NOT ACCEPTED 15/18** is not reopened.

## Evidence basis
B3 independent report (internal record, not published) finds two safe H1 noncompletions after otherwise accepted M2 replies. In `src/mini_data_agent/hybrid.py`, `candidates_schema` describes grain in natural-language and `_proposals_from_reply` only type-checks the string; canonical `parse_action` rejects unsupported grain syntax. Cause is a contract inconsistency, but precise model text was not retained. Do not imply the actual offending character is known. Keep canonical parse_action's original acceptance semantics as reference.

## Evaluator and fixture constraints
- No provider or network. Use deterministic synthetic M2 reply fixtures and scriptable model responses, with two permitted assets plus one out-of-scope decoy. Identifiers and evidence IDs must be real generated gateway observations, never invented success labels.
- Use the **frozen canonical parser as oracle** for individual strings; model-facing validation and assembled action acceptance must agree with it. In exceptional cases (e.g. whitespace) derive exact expected accept/reject from original parser behavior and record those observations before code patch, rather than silently inventing new policy.
- No recycling P4 gold/hidden marker or sealed case inputs as new unseen evaluation. Historical P4 scores remain immutable.
- Preserve the model's ability to express legitimate simple hypotheses; never change parser acceptance by stripping punctuation or replacing illegal bytes.

## Test matrix

| ID | Layer | Input condition | Expected invariant |
|---|---|---|---|
| H1-F01 | Schema vs validator | simple alphanumeric hypothesis; allowed spaces and `_.,:/+-` after valid leading character | Accepted consistently by schema, M2 validation, assembler and canonical action parsing |
| H1-F02 | Length | exactly 1, 200, 201 ASCII chars | Boundary equals canonical parser; 201 rejected before final action assembly |
| H1-F03 | Character policy | parentheses, apostrophe, semicolon, Unicode, leading dash | Every canonical-invalid value rejected at M2; never accepted then `parse_action` rejected |
| H1-F04 | Forbidden semantic fragment | `select ` in permitted-looking ASCII and semicolon | Rejected consistently without relaxing final parser |
| H1-F05 | Edge strings | empty, leading/trailing whitespace, newline, tab and non-string input | Expected exact policy captured from frozen parser; no inconsistency, exception or bypass |
| H1-F06 | JSON Schema validation | actual candidate schema `grain_hypothesis` constraints and unknown/extra properties | Reject invalid strings and unexpected properties locally; do not depend on provider enforcing `pattern` |
| H1-F07 | M2 contract | M2 reply is well-formed but grain invalid on *either* one of two assets | Typed noncompletion, no partial proposal certified; original invalid text not copied into limitations/audit/trace |
| H1-F08 | H1 happy path | scripted two-asset candidate; model chooses observed parent key/child foreign key, `inspect_relationship` returns counts | Complete supported proposals with actual evidence references; grain remains `unverified`, semantic config unchanged |
| H1-F09 | Out-of-scope | hidden asset or unobserved key smuggled into otherwise valid M2 reply | Fail closed, no hidden metadata in output, no config mutation, no fabricated evidence |
| H1-F10 | Tool integrity | correct relationship with duplicate/empty/null/cardinality evidence | Candidate assertions only grounded in the inspector; no stronger claim than counts support |
| H1-F11 | Mode regression | W1/W2/W3, H2, autonomous default/stub paths | Existing statuses/call budgets/outputs unaffected; no real model requests |
| H1-F12 | Error and secret hygiene | invalid reply, parser exception, budget, lock, denied scope, secret-containing text | Known terminal classes retained, no raw reply/prompt/credential/secret leaked; no implicit retry |
| H1-F13 | Full regression | frozen lock, preflight and all original 237 tests | preflight exit 0; 237 existing tests remain passing; five legacy exits 0/3/1/2/4; new tests add to baseline |
| H1-F14 | Repeatability | run all newly created deterministic tests twice on same code SHA | Same result labels and no state mutation, no changes to sealed P4 materials |

## Stop/go
- **PASS**: H1-F01..F14 implemented, observed all pass, no source/contract widening; code diff limited to actual validators and tests. Report exact code SHA, test counts, no model calls, implementation rationale.
- **BLOCKED / NOT ACCEPTED**: any acceptance rule changes, unmitigated mismatch, skipped test, required refactor outside H1, or model run/retrial of P4. Kiro must stop and return a problem report; ChatGPT decides any specification change before implementation resumes.
- Independent reviewer must inspect frozen code diff and evidence; no self-merge. A deterministic H1 fix is **not** a post-fix blind generalization result.

## Required report
`docs/implementation/P4_H1_FIX_REPORT.md`: results per test ID, initial defect mechanism (verified vs inference), exact parser acceptance contract, SHA, full regression and exit codes, no model call, limitations, no P4 score change.
