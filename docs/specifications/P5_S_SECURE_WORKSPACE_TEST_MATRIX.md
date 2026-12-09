# P5-S — ChatGPT-frozen local workspace permission hardening v1

Status: **design / experiment frozen 2026-12-01**; no code has yet been changed. Handoff for Kiro implementation only; separate independent reviewer required. Current accepted product baseline P5-B PR #8, main after docs-only corrections. E3 in P5-C/D report showed that under shell umask `022`, the workspace DB (including hidden data), policy, config, evidence and audit can become world-readable; `umask 077` prevents that but is an operator instruction, not secure default behavior.

## Objective, non-goals and minimum threat model
A local operator who creates a *new* sealed workspace via supported core CLI must obtain private workspace directory and sensitive artifacts even when parent shell runs `umask 022`. The local stdio MCP server must **fail closed before servicing any call** when it binds an already-existing workspace whose permissions expose sensitive material to other local users, rather than silently operating on world-readable data. Respect existing trusted operator ownership and avoid surprising chmod of arbitrary pre-existing files.

* POSIX/Linux only (Windows unsupported); for POSIX user/group file permissions, 0700 directory and 0600 file are the reference modes.
* The patch does **not** defend against privileged OS users, malicious same-UID processes, hostile trusted-writer config changes (F2), symlink races outside the trusted workspace, distributed server tenants, or encryption-at-rest; document these limits. No new MCP tools or CLI flags, no change to metric business values, semantic verifier, Gateway, evidence identity, terminal exit-class names or user-visible data except safe permission diagnostics.
* No wrapping the whole test suite in `umask 077` as a substitute for true implementation. No process-global `os.umask` toggles while MCP worker threads or other process tasks are running; all safe defaults should be applied via file/directory creation modes or a clearly documented process-entrypoint-only secure umask set before any worker starts. Do not silently tighten permissions on arbitrary *existing* operator files; instead refuse with safe code and migration instructions.

## Predeclared deterministic acceptance (baseline 341 tests)

| ID | Setup | Required observation |
|---|---|---|
| S01 | Spawn a **fresh subprocess** with umask 022; create new sealed commerce fixture using shipped core CLI | New workspace and evidence/traces subdirs owned by user and not group/other accessible (prefer 0700); DB, manifest, policy, lock file and newly generated artifacts non-group/non-world-readable (prefer 0600); no data leak window via a publicly traversable directory |
| S02 | Same clean fixture with umask 077 | All normal outcomes correct and permissions private, no regression |
| S03 | Generate evidence, audit, profile/metric tasks with umask 022 | Every created file and directory obeys private default; evidence and trace content hashes remain correct, five exit classes unchanged |
| S04 | MCP startup against an explicitly pre-existing insecure workspace (dir 0755, DB 0644, policy/config 0644) | Startup **refuses** or produces guaranteed fail-closed `run_error` *before* data tool result, outputs only safe error code, no physical path/secret, no data/evidence leak or business-metric certification |
| S05 | MCP startup after operator independently changes permissions to secure modes; or a workspace created with secure new CLI | Six tools work; metric certified only when actual existing verifier rules pass; no false positive permission rejection |
| S06 | External operator configuration: one group/world-readable file under an otherwise secure workspace, symlinked policy/data file, or directory path that traverses a public parent | Refuse clearly unsafe **workspace-owned** artifacts and symlink escapes. Public system ancestor directories (e.g., `/tmp`) need not themselves be 0700 when final workspace component is private. No silently changed file contents or ownership |
| S07 | Existing workspace/DB/config bytes before and after a refused start; concurrent read/write probe | No mutation or permission autocorrection of pre-existing workspace; no new untrusted write or unauthorized path access; locks remain authoritative |
| S08 | Two successive server sessions and two concurrent legitimate requests | Accepted serial/snapshot behavior, lock conflict safe; permissions remain private; worker subprocess preserves necessary access |
| S09 | Output/log confidentiality under refused startup and invalid permissions | Stdout is empty or strictly JSON-RPC as appropriate, stderr redacted, no paths/credentials; status/exit codes stable and documented |
| S10 | New test mutation on default 022 (e.g. remove secure workspace creation or disable permission precheck) | At least one required new security test fails when safeguard is removed; record fault-detection check |
| S11 | New code with no optional SDK installed | Original CLI and 314 pre-P5 tests run, P5 MCP extra still optional; no unwanted dependencies |
| S12 | Frozen new SHA on clean env | All preexisting **341** tests, 24 MCP matrices, and S01–S11 pass; Python 3.11 plus available 3.12/3.13 smoke; **0 unexpected skip** |

## Code audit seams (not implementation prescription)
- Workspace creation and locking: `src/mini_data_agent/fixtures.py`, `resolve_workspace`, `workspace_lock`, `_atomic_json`, `create_fixture` and other fixture variants.
- Evidence and logs: `src/mini_data_agent/evidence.py` (`EvidenceStore`, `AuditLog`), trace creation in runtime and any additional files created by other modes.
- MCP binding: `src/mini_data_agent/mcp_adapter/config.py:bind_startup` / `current_pin_problem` before `server.run`. Respect existing sha/scope and path checks.
- Any file-mode check must inspect actual trusted workspace filesystem with owner and symlink constraints; never trust client-supplied metadata. Existing secure files remain unchanged.
- Existing P5-C quickstart `umask 077` remains recommended defense-in-depth; documentation explains secure behavior and rejection/migration command without leaking data.

## Stop and escalate
If exact permission enforcement cannot be achieved within a small bounded patch, particularly DuckDB database creation / atomic replacement and existing workspace compatibility, return `BLOCKED` with source-level evidence and a narrower ChatGPT-reviewed alternative; do NOT rewrite core execution or change tests/expected statuses on your own. Record security boundary tradeoffs. Historical P4 strict NOT ACCEPTED (15/18) unchanged.

## Deliverables
Dedicated `fix/p5-secure-workspace-defaults` code branch from current main; actual code + tests, `docs/implementation/P5_S_IMPLEMENTATION_REPORT.md`, frozen code SHA and one Draft PR. Independent review separate from coding. No license, version, public, tag or release action.
