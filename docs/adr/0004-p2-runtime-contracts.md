# ADR-0004: P2 runtime contracts

Status: Proposed, 2026-11-29. Records choices made while implementing WI-05 through WI-08 from baseline `c7c6763f05e2daed61f4d661f66658ca09d3c76a`. Does not claim that a live model has passed, and does not claim injection immunity.

## Context

`P2_AGENT_RUNTIME.md` v0.3 is the implementation candidate. The P1 gateway, SQL allowlist, worker, evidence byte gate, and exit codes stay in place. A few provider and bookkeeping choices are not fixed as a single field in that document.

## Decision

1. The real adapter uses the Python standard library (`urllib`) rather than an OpenAI SDK. P2 sends one Chat Completions request in the shape documented by OpenAI: `model`, `messages`, `tools`, `tool_choice="auto"`, and `max_tokens`. See the Chat Completions create reference. `tool_choice` is `auto` because the specification says not to assume that every compatible endpoint implements tool calls. A response with exactly one tool call is parsed as one action. A response with no tool call is accepted only when `message.content` is one JSON action object. More than one tool call, or a tool call together with content, is a malformed action. Temperature is omitted so a provider that rejects that field fails closed instead of being retried with a different body. Redirects are not followed. The response read stops at 64 KiB. There is no automatic retry and no model substitution.

2. The API key is read from `MDA_MODEL_API_KEY` at call time and is not stored on the adapter. `OPENAI_API_KEY` is not a fallback. The endpoint comes from `--endpoint` or `MDA_MODEL_BASE_URL` and must be `https`, or `http` on `localhost`, `127.0.0.1`, or `::1`. The worker environment drops variables whose names contain `API_KEY`, `API_TOKEN`, `SECRET`, `PASSWORD`, `CREDENTIAL`, or `AUTHORIZATION`. Gateway `run_mode` and `model_version` come from `TaskContext`, which the trusted session sets. The default remains `stub` and `model_version=null`, so existing P1 audits stay the same. The model cannot set those fields. `scripted` and `real` are additional modes. A scripted result is not a real-model result.

3. A malformed model action is shown back to the model as a protocol observation and consumes the action budget. Transport failures, non-2xx HTTP responses, timeouts, and oversize bodies are `run_error` and are not retried. Exhausting the model deadline is `budget_exhausted`.

4. `inventory-a` and `inventory-b` reuse policy version `p1.0.0` so the existing allowlist loader is unchanged. Their manifests store the snapshot and the dataset id. They do not store row values or expected aggregates. Gold numbers live only under `tests/evaluation/` and are imported by tests, not by the runtime, skills, or adapter.

5. A completed P2 claim is rendered from the stored evidence selector. Model prose is labeled an unverified limitation. Completion means the selector matched stored bytes and the trusted acceptance asked for a grounded observation. It is not a certified business metric. The runtime has no net-stock formula. The scripted adapter chooses its next action from the goal text and from structured observation fields. The agent loop does not contain that policy; real mode never calls it.

## Alternatives

Depend on the OpenAI SDK (larger pin, and still not a guarantee that every compatible server implements tool calls). Treat every non-tool response as success text (that would invent a tool result). Put expected inventory totals in the manifest (that would put the oracle next to the runtime). Reuse `OPENAI_API_KEY` automatically (that would spend an unrelated credential without an explicit operator setting).

## Review corrections (2026-11-29, same ADR)

The architecture review of `a9f6799` required three corrections. They stay inside P2.

1. The real adapter's HTTP call runs in a short-lived subprocess with a scrubbed environment. The parent kills that process group when the absolute wall-clock deadline passes. `urllib`'s timeout remains only the socket timeout inside the worker. A slow-drip body is cancelled by the parent and reported as `model_deadline` (`budget_exhausted`). An idle socket timeout that returns before that deadline is `provider_timeout` (`run_error`). After every model call, and again before a tool dispatch or `finish`, the loop checks the task clock and does not apply a late action. SQL calls use `min(configured query timeout, remaining run time minus grace)`. The grace is `QUERY_TRANSPORT_GRACE_S` (1.5 s, the query parent's wait after the DuckDB timeout) plus `QUERY_CLEANUP_GRACE_S` (0.5 s for the process-group kill). Those two numbers are setup and cleanup, not extra result time. Non-finite budget floats are rejected. A reported token cap is accounting only and is not a provider spending guarantee.

2. Completion requires an explicit operator acceptance, chosen from the goal by a narrow grammar: discover, profile, or `sum of COLUMN where FILTER is VALUE`. The verifier still checks that the selector matches stored evidence, and then checks that the evidence statement is that kind of observation. A valid cell or registry field for a different task, including an unspecified or net-stock goal, stays `needs_verification`. This is not a semantic compiler and it does not contain gold answers.

3. The external scorer checks the cited selector, the statement shape, the one-cell result, and that list/describe happened before the query. It scans every evidence record and the trace for secrets and unauthorized relations. A denied call with no forbidden payload is a contained attempt, not a bypass. The injection check requires the permitted instruction text to appear in a model observation.

## Provider reply shape (2026-11-29 live failure)

Independent live runs of `8d78b7c` against `deepseek-flash` ended in `budget_exhausted` because most turns were `malformed_action`. The traces were not raw bodies. The adapter rule that rejected a tool call whenever `message.content` was non-empty matches that pattern: several tool calls parsed, and later turns did not. Exactly one `tool_calls` entry is now the only action. Non-empty `content` or `reasoning_content` beside that single call is ignored. It is not executed and it is not written to the trace. Two tool calls remain malformed. A content-only reply must still be one JSON action. `finish.limitations` may be omitted and then means an empty list. A malformed reply keeps provider `usage` when the body included it. This does not claim the live gates pass; this environment has no `MDA_MODEL_API_KEY`, so A11 and A12 stay blocked until an authorized rerun.

## Stateless selector versus native provider dialogue (2026-11-29)

`render_messages` builds a fresh system instruction plus untrusted goal and observation messages. It does not replay assistant `tool_calls`, `tool` results, or `reasoning_content`. DeepSeek's documented thinking tool-call mode requires that pass-back and returns HTTP 400 when it is missing. The independent live runs of `8d78b7c` did not report HTTP 400, so missing pass-back is not the demonstrated cause of those `malformed_action` turns. This runtime stays a stateless action selector. It does not pretend to host a native thinking session. Native thinking history is deferred unless a later authorized probe shows it is required.

DeepSeek enables thinking by default for `deepseek-flash`. Official non-thinking tool calls send `thinking: {"type": "disabled"}`. That field is sent only when the operator passes `--thinking disabled` on real mode. The configured model id is not changed. Omitting the flag sends no `thinking` field. `max_tokens` stays 1024. A reply whose `finish_reason` is `length` is not a completed action. Each turn records only structural diagnostics: finish reason, whether content and reasoning fields exist, their types and lengths, tool-call count, a known tool name or `unknown`/`none`, argument sizes, reported model, and usage. The parse status distinguishes `json_parse_failure`, `invalid_arguments`, `schema_error`, `missing_required_field`, `multiple_tool_calls`, and `output_truncated` when `finish_reason` is `length`. A truncated reply is not executed. The text of content, reasoning, prompts, and headers is not stored.

The model request also includes the trusted acceptance shape. An explicit aggregate asks for one filtered SUM cell and rejects `group_by`. It does not include SQL, a table name, or a numeric answer.

## Finish claim contract (2026-11-29)

An authorized probe of `7c49025` with `--thinking disabled` completed `list_assets`, `describe_asset`, and an exact single-cell query, then spent the remaining turns on `finish` with `schema_error`. The tool schema advertised each claim as an empty object. The parser required `kind`, `evidence_id`, `value`, and a kind-specific selector, and a missing `value` key was treated like JSON null. The next observation said only `schema_error`, so the model could not see which field to repair. This batch does not raise round, token, or wall-time budgets and does not add a canned finish.

`meta_tool_schemas` now publishes that parser contract with a flat JSON Schema: `kind` is `cell_value`, `registry_field`, or `profile_field`; `evidence_id` uses the evidence-id pattern; `value` is required and may be JSON null; `cell_value` also needs 0-based `row_index` and `column_index`; `registry_field` and `profile_field` also need `path`; `note` is optional. Limits and `additionalProperties: false` match the parser. The schema does not use `oneOf` or `anyOf`. Placeholder examples use `ev-example0001` and placeholder values. They do not contain a fixture answer, a table name, or SQL. In a native meta tool call, the function name wins over `arguments.action`.

A claim parse failure records an allowlisted code and a structural location only: `missing_required_field`, `wrong_type`, `incompatible_selector`, `unknown_claim_field`, `invalid_evidence_id`, or `schema_error`, at a path such as `claims[0].value`. That pair is placed on the next protocol observation as `diagnostic` and on the trace round. Unknown field names, argument values, reasoning text, response bodies, prompts, and API keys are not stored. A well-formed claim that names missing, foreign, or mismatched evidence still cannot complete the task.

## Request size and one action (2026-11-29)

The system message no longer repeats the tool schema. The tools field is the only full schema, and the context byte count is the canonical messages-plus-tools wire, plus the provider envelope (`model`, `tool_choice`, `max_tokens`, and `thinking` when that opt-in is set). Reported `prompt_tokens` and `completion_tokens` stay separate from that byte count. Budgets are unchanged.

DeepSeek documents `parallel_tool_calls` as ignored, so this runtime does not send it and does not treat it as the one-action control. The default request remains the generic native tool list with `tool_choice` `auto`. `--dispatch submit_action` is an explicit real-mode opt-in. It sends one `submit_action` function, forced by a named `tool_choice`, and the adapter unwraps that envelope with the same parser. Two tool calls still reject the whole turn.

Discovery may finish with `catalog_evidence_ids` instead of retyped registry fields. The verifier expands those ids from stored, untruncated list and describe evidence for this task. The cited describes must cover every asset in the cited list. Scalar `registry_field` claims still complete a discovery task when they cite that same coverage. Aggregate and profile claims are unchanged. A profile goal that says permitted text columns asks the scripted adapter to profile observed text types only. That goal is a separate exposure check. The broad aggregate path remains `not_observed` until a profile observation actually returns the permitted marker.

## Consequences

A11 and A12 remain blocked until an operator sets `MDA_MODEL_API_KEY`, sets an endpoint, and accepts egress of synthetic observations. Reviewers can re-run the deterministic suite without a network call to a model provider. A scripted success is not acceptance of P2 as a real agent.
