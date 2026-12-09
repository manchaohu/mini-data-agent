# P5-C / P5-D — ChatGPT-owned release-readiness contract v1.0

Status: **design frozen 2026-12-01 for engineering and audit**, not a Public/release authorization. Base `main` `a8c0956007d3275af70c3617bceb5d7da4236f3b`. P5-B independently accepted and merged via PR #8 at `5ac08fb4e7faac5a6a1146ab6a75ab6185e1d5c6`; exact reviewed product code `7137902c4e2501a64aeda4ea0d9db35a69fa85cd`.

## Ownership, evidence and non-goals
- **ChatGPT** designs experiments, documentation contract, evidence gates and release criteria, resolves specification conflict, independently reviews Kiro deliverables.
- **Kiro** implements docs, demo/inspection scripts, packaging and audit *evidence*, executes the design, and opens one Draft PR; cannot revise expected labels or redefine gates. A separate independent reviewer validates final release readiness.
- **Owner** alone authorizes changing repository to Public, issuing tag/release, or selecting a legal project license. No automatic authorization from previous P5-B acceptance.
- This batch is **not** additional autonomous/Hybrid development, not a new P4 blind experiment, not production hardening, and not a new MCP tool. No changes to P1–P5-B Gateway, policy semantics, metric compiler or SDK contract without a versioned blocking design review.
- Keep historical P4 verdict **strict NOT ACCEPTED 15/18**, H1 deterministic repair ACCEPTED, P5-B MCP integration independently ACCEPTED. Do not combine them into a synthetic “AI success rate”.

## P5-C: user-facing interoperability and learning materials

| Case | Deliverable / procedure | Acceptance |
|---|---|---|
| C01 | Fresh clone and `pip install .`, `pip install ".[mcp]"`, `mini-data-agent-mcp --help` | Core still works without SDK, optional MCP installed/pinned, exact version and command documented |
| C02 | One script or step-by-step tutorial builds **synthetic sealed** example workspace and confirmed semantic config | No private fixture, gold or credential required; exact files and deterministic independent expected number described |
| C03 | Official Python SDK client starts stdio server and lists six exact tool names | Proven end-to-end output, current v2 imports/API/protocol stated, no stdout contamination |
| C04 | Client calls list→describe→profile→inspect→get_semantics→compute_metric | Real evidence and bounded result; certified metric only if `completed` + `certified=true` + mandatory rules, unknown config produces `needs_verification` with no certified value |
| C05 | Supported MCP Inspector CLI (or other **actually tested** host) lists tools, computes metric, denies hidden asset | Actual tested command/version/output; Inspector `version=\"1\"` must remain a **string**, not coerced integer; no unsupported host claim |
| C06 | Architecture diagram matches implementation paths and security boundaries | Illustrates trusted startup binding, SDK `tools/call`, single-locked task, Gateway, semantic verifier, evidence/trace, optional MCP extra. No invented remote HTTP or generic SQL |
| C07 | README EN/中文 navigation + Quickstart, example outputs, 5 terminal statuses/`isError` mapping | `completed` observation has `certified=false`; business-completed metric has `certified=true`; `needs_verification` is not success; no raw result construed as instruction |
| C08 | Safety and support limitations | Disclose F1 SDK malformed JSON no `-32700`, F2 inferred trusted-workspace writer race, F3 per-workspace concurrency/locks, F4 Inspector quoting, F6 argparse stderr usage; require exclusive trusted workspace write privileges; prompt-injection strings are untrusted data, not a promised defense against all attacks |
| C09 | Repeat tutorial from pristine cloned SHA in clean env, with version/output capture | Document reproducible commands, exact SHA, expected actual outputs; all pre-P5-C 341 tests and MCP 24 gates still pass; zero unnecessary skips |

## P5-D: provenance, packaging, repository and security audit

| Case | Procedure | Required evidence |
|---|---|---|
| D01 | Inventory own code, reused project modules, generated test/review artifacts and third-party bundles | Per-source license/provenance table, repo-link or tagged commit, attribution obligations, unresolved items marked pending |
| D02 | Verify `mcp==2.3.0` and 30 transitive distributions against actual pinned package metadata **and original license files** | Exact versions, SPDX identifiers and license text/NOTICE obligations, no assumption that installed METADATA alone is legal clearance |
| D03 | Recommend one coherent project license (e.g., MIT or Apache-2.0) based on audit; owner has not yet selected | Written recommendation + tradeoff + compatibility and attribution; **do not publish a LICENSE as final or flip visibility without owner consent** |
| D04 | Audit vendored assets, generated docs, images/diagrams, test logs, independent reviewer artifacts and Git history for secrets, P4 gold, reviewer passphrase, private blobs and credential strings | Redacted per-category findings with severity/action; avoid printing secrets. **Do not redistribute private P4 material into open-source repository**. Repository history matters; do not claim “no secrets” from HEAD scan alone |
| D05 | Build clean wheel/sdist from pinned SHA; install both core and `[mcp]` into clean isolated environments | Package metadata, entrypoint, resource files, Python supported versions, executable smoke and all original 341 regressions; repeat failures recorded |
| D06 | Analyze dependency CVEs, SDK protocol/wire quirks, basic threat model, privilege boundary and file permissions | Timestamped advisory-source/versions and findings; F2 trusted writer race remains explicit residual risk, no sandbox or production-security claim |
| D07 | Check repository documentation and source integrity: P4 verdict, H1/P5-B evidence, artifact links, no dead paths, current commands and package 0.3.0 vs proposed preview version | Consistent truthful README, CHANGELOG/RELEASE_NOTES candidate, migration/version proposal; **no tag or version bump just to look like release** |
| D08 | Source-level allowlist and published API contract audit | Exactly six advertised tools, no arbitrary SQL/path/auth, no hidden permission expansion from example or packaging; no data mutation except intended audit/trace files |
| D09 | Independent red-team review of the artifacts intended for Public, including secrets and license outcomes | Separate reviewer verdict `READY_FOR_OWNER_DECISION` or `BLOCKED`. Kiro self-checks alone do not authorize release |
| D10 | Produce one actionable release checklist: prerequisites, missing legal choices, privacy findings, tag/version plan and rollback note | No Public/release action; owner explicitly decides license, visibility, version, first release and whether documentation is sufficient |

## P5-C/D global gates and handling blockers
- Existing product code is frozen at accepted P5-B. Docs/scripts can change; any additional runtime change requires **ChatGPT versioned design approval** and independent re-review of affected gates.
- **Engineering DONE, release BLOCKED** is a valid result if a license, CVE, private asset, host limitation or owner decision is outstanding. Do not fabricate full approval.
- All P5-C tests are runnable without model keys; use synthetic data only. All package dependencies are public; if network is unavailable, document proof source/cache provenance. Do not send model prompts or private evidence to external tools.
- Write `docs/implementation/P5_CD_RELEASE_READINESS.md` including 9 C-cases and 10 D-cases with actual command, observed outcome PASS/FAIL/BLOCKED, SHA, provenance citations/URLs, reviewer limitations, and specific next actions.
- One Draft PR to `main` is allowed for non-release changes and reports; **no self-merge**. Independently verify before any license, Public or release tag decision.
