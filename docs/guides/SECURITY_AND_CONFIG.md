# Configuration and security notes

Scope: a single trusted operator on a local POSIX machine. This is not a multi-user, remote or production security claim. Findings and open decisions are in docs/release/RELEASE_CHECKLIST.md (internal record, not published).

## Who controls what

| Control plane (trusted operator) | Data plane (untrusted input) |
|---|---|
| `mda import` and its config: source paths, asset names, scope, visibility, excluded columns, type overrides, resource limits | File contents, column names, cell values, comments, DuckDB object names and definitions |
| `mda semantic install` and the semantic document | Model replies and candidate proposals |
| Workspace creation, permissions, budgets, `MDA_MODEL_*` environment, `--accept-egress` | Tool arguments sent by an MCP host |

The import and semantic-install operations are not model tools, MCP tools or gateway tools. No gateway, orchestrator, hybrid or MCP module imports them (checked by a test). The six MCP tools, the Gateway and the SQL allowlist are unchanged by MDA-01.

## Files and permissions (POSIX/Linux)

* `mda import` creates the workspace directory `0700` and `fixture.duckdb`, `manifest.json`, `policy.json` as `0600`, regardless of the shell umask (checked under umask 022). `evidence/`, `traces/`, `audit.jsonl`, `.run.lock` are created `0700`/`0600` by the kernel.
* Existing directories are never made safe for you. The importer, `mda` commands, the Streamlit pages and `mini-data-agent-mcp` refuse a workspace whose directory or files have a group/other permission bit, are owned by another user, or are symlinks, and print the migration command (`chmod 700 WORKSPACE && chmod -R go-rwx WORKSPACE`, run by the owner) with no path or file content. The check runs at startup and again before every call.
* Your source files are opened read-only. Their bytes and modes are unchanged after an import (tested).
* Not covered: ancestors of the workspace (for example `/tmp`), root, other processes running as your user, POSIX ACLs, backups, encryption at rest. Foreign-owner refusal is tested by simulating `geteuid` because the test environment runs as root.
* The original `python -m mini_data_agent run ...` CLI uses the same check (MDA-01-R). Before any model initialization, provider request, data work or workspace write it verifies the root directory, the sealed files, the audit and lock files, the `evidence/` and `traces/` entries and, when the run binds one, the `--semantic-config` file. A group/other permission bit, a foreign owner or a symlink gives exit 2 with a stable code (`workspace_insecure`, `workspace_not_owned`, `symlink_escape`), a message without any path, and no change to the workspace. A missing directory is reported (`workspace_missing`) and is not created. There is no bypass flag and nothing is chmod-ed for you. Runs on valid workspaces keep their JSON and exit codes (0 completed, 1 rejected, 2 run_error or input error, 3 needs_verification, 4 budget_exhausted).
* `python -m mini_data_agent fixture` accepts only a path that does not exist yet (created `0700`) or an existing **empty** directory that you own with no group/other bit. It refuses an existing workspace or any non-empty directory (`workspace_exists`), a loose directory (`workspace_insecure`), a foreign-owned one, a symlink and a file, before anything is written, and it never overwrites a snapshot, manifest or policy. The Python function `create_fixture` keeps its library behavior; the gate is the command's policy.
* Windows and non-POSIX filesystems are not supported (the workspace lock uses `fcntl`; the mode semantics are POSIX).

## Import isolation

The importer copies a source into a private staging directory and loads the **copy** in a separate Python process with: DuckDB `enable_external_access=false` and `lock_configuration=true` (SQL cannot turn them back on), one allowed path, no extension install or autoload, bounded memory, CPU and written size, a wall-clock timeout, a scrubbed environment (no provider keys). A model, an MCP host or a data file cannot submit a path, an import SQL statement, a permission or a resource limit. For DuckDB sources only the named **base table** is read; views, macros and sequences in the source file are never evaluated, and a `.wal` next to the source is refused rather than replayed.

Hostile content that is tested: a CSV cell that looks like a `read_text(...)` call, SQL and `ATTACH` text in cells, a DuckDB source with a file-reading view and macro, hostile column names, binary and invalid UTF-8 files, a FIFO, a directory, symlinks (final and ancestor), oversize files, too many rows or columns, malformed CSV, and format mismatch.

## Model use and data egress

* Default everywhere: no network, no model. Workflow mode (`mda bi`, MCP `compute_metric`) never builds a model adapter (the recorded trace shows zero model calls).
* A real hybrid run needs `MDA_MODEL_API_KEY`, `MDA_MODEL_BASE_URL` and a model id **and** the explicit opt-in `--accept-egress`. What leaves the machine is the bounded observation the existing hybrid contract already shows a model: authorized asset and column names, types, aggregate counts and min/max values, plus a fixed instruction. Hidden assets and excluded columns are not in the snapshot scope and cannot be sent. If you do not want your column names or text bounds to leave, do not use real mode.
* The key is read from the environment only. It is passed to the kernel child process only for a real run; every other secret-looking environment variable (`*KEY*`, `*TOKEN*`, `*SECRET*`, `*PASSWORD*`, ...) is dropped from the child. Output and evidence redact `password=`/`token=` style text.
* No telemetry. The Streamlit pages start with `--browser.gatherUsageStats false` and bind `127.0.0.1`.
* The attempt ledger (`MDA_MODEL_LEDGER`, default `~/.local/state/mini-data-agent/model_ledger.jsonl`, mode `0600`, directory `0700` and owned by you, no symlinks) stores model id, attempts, status, tokens and duration only. Since MDA-02-R04 every model call, in the app runner and in the professional apps, first takes an inter-process lock (`<ledger>.lock`), validates the whole ledger strictly, checks the caps (20 per model, 40 in total, at most 2 models) and durably writes a reservation line **before** the call; a settlement line follows. An interrupted or failed call stays counted; only a reliable smaller actual count lowers a reservation. A malformed, negative, unknown-field, oversize, foreign-owned or group/other-readable ledger blocks the call (BLOCKED, exit 5) and is never skipped, reset or credited. Older ledgers in the previous line format stay valid.

## Untrusted text in the interface

Everything from data is shown as text. The CLI prints redacted, single-line, printable renderings. The Streamlit pages use `st.text`, `st.code` and tables for data and never `unsafe_allow_html`. A column or note that looks like an instruction is flagged `instruction_like_text_observed (treated as data)` in the report and in the profile result; it never changes behavior. No prompt-injection immunity is claimed for a real model. The hybrid contract only lets a model name observed assets and columns and never cite evidence, and a rejected reply is a non-completion (`needs_verification`).

## MDA-02 professional apps

* One query path: every statement is a gateway dispatch (allowlist, read-only worker, ceilings, evidence, audit). `plan_query` is the single new kernel operation: fixed modes, SQL already authorized, refused unless the trusted caller sets the task kind `sql_advisor`.
* `WS/pro/` is created 0700 with 0600 files, never through a symlink, and every document carries a content hash; a changed rule set, draft or report is refused or fails verification (`mda pro verify` also re-hashes the evidence).
* Third-party libraries get only authorized, bounded, in-memory data. No network, telemetry or cloud service is used (Great Expectations analytics are off; the tests run with sockets blocked). Third-party result lists are not stored.
* Operator inputs (rule sets, analysis definitions, MetricFlow YAML, SQL) are validated strictly before use; YAML anchors, tags, duplicate keys, non-finite numbers and templates are refused. Approval of a semantic draft is a CLI-only operator act and never overwrites an installed document without its hash.
* One operation, one absolute deadline (90 s ceiling, never raised); see the Time budget section of the professional apps guide. Third-party computation runs in a killable local child without credentials, database or workspace paths (MDA-02-RF3).
* Model proposals need `--proposals real`, `--accept-egress`, credentials and room in the attempt ledger; a reply is untrusted text that goes through the same validation as operator input.
* New dependencies and their licenses: `requirements-professional.lock`; `pip-audit` of the closure found nothing (pip and setuptools of the virtualenv itself are the only findings; see the MDA-02 evidence log).

## Environment variables

| Variable | Used by | Meaning |
|---|---|---|
| `MDA_MODEL_API_KEY`, `MDA_MODEL_BASE_URL` | real hybrid runs | provider credentials and OpenAI-compatible endpoint |
| `MDA_MODEL` | real hybrid runs | default model id when `--model` is omitted |
| `MDA_MODEL_LEDGER`, `MDA_MODEL_ATTEMPT_CAP`, `MDA_MODEL_TOTAL_CAP` | real hybrid runs | ledger path; caps can only be lowered from 20 per model and 40 in total |

## Dependency and license posture

See [docs/release/THIRD_PARTY_LICENSES.md](../release/THIRD_PARTY_LICENSES.md). Core: DuckDB, SQLGlot (MIT). Optional extras: `mcp` (MIT) and `streamlit` (Apache-2.0) with their locked closures. `certifi` (MPL-2.0, weak copyleft) is in the optional UI closure, unmodified. No license is granted by this repository yet; the Apache-2.0 files under `docs/release/candidates/` are candidates awaiting owner approval.

## Migrating an existing workspace or a script

* **A workspace made before P5-S, or with a loose umask, or copied by hand.** The first `run`, `mda` or MCP start prints `workspace_insecure`. As the owner, run `chmod 700 WORKSPACE && chmod -R go-rwx WORKSPACE`, or rebuild into a new directory. The application never does this for you.
* **A semantic config you copy in.** Use `install -m 600 examples/semantic/commerce_v1.json WORKSPACE/semantic.json` (a plain `cp` under umask 022 gives `0644`, which a run that binds it now refuses). `mda semantic install` already writes `0600`.
* **A script that runs `fixture` twice into the same directory.** The second call now exits 2 with `workspace_exists` and leaves the workspace untouched. Use `rm -rf` on a workspace you want to discard (your decision, not the tool's) or a new directory per run.
* **A script that parses the refusal.** The JSON is the usual input-error document (`status: run_error`, `limitations[0]` starts with the stable code and a colon) and the same line goes to stderr.
