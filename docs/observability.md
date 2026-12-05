# Observability: one log line per request

Every call to `answer()` produces one structured record, `request-log/v1`, built by
`src/anp_agent/request_log.py` from the final state. It says what the operation needs to know
about a request: identity, tool calls, tokens, cost, latency per stage, the guardrail and the
outcome. The decision and its alternatives are in
[adr/0002-request-logging.md](adr/0002-request-logging.md).

## Where the line goes

| Where | How |
|---|---|
| Library | `answer()` returns the record under `request_log` and emits it as one JSON line on the `anp_agent.request` logger, at INFO. The package adds only a `NullHandler`, so nothing is printed unless the caller configures a handler. |
| CLI | `anp-agent --log-request "…"` writes the line on stderr, alone, with no level or time. |
| Lambda (`aws_lambda.py`) | The handler writes the line to stdout. It uses its own handler with the `%(message)s` format and `propagate = False`, because the runtime's root format prefixes level, time and request id, which would stop Logs Insights from discovering the JSON fields. CloudWatch Logs keeps the line. |
| Evals | `run_agent_evals.py` stores the record as `request_log` in each JSONL line, with `request_id = <run_id>/<case>/r<repeat>`. `latency_report.py` then shows seconds per stage. |

## Schema

**Conventions:**
- One compact UTF-8 JSON line per request, about 1.2 KB.
- Field names in snake_case.
- Seconds with 3 decimals; US$ unrounded.
- Objects nest one level only, so Logs Insights discovers `latency_s.total` and similar
  fields by itself.

**Versioning:**
- Adding an optional field keeps v1.
- Renaming or removing a field, or changing its meaning, makes `request-log/v2`.
- Every query filters on `schema`.

| Field | Type | Meaning |
|---|---|---|
| `schema` | str | `"request-log/v1"` |
| `request_id` | str | `answer(..., request_id=)`: in the Lambda, its `aws_request_id`; in the evals, `<run_id>/<case>/r<rep>`; otherwise a new uuid4 |
| `started_at` | str | Start of the request, ISO 8601 UTC with milliseconds (`…Z`). CloudWatch's `@timestamp` is the ingestion time. |
| `agent_version` | str | Version of the `anp-agent` package |
| `agent_commit` | str \| null | The `ANP_AGENT_COMMIT` environment variable, set at deploy. The library never runs git. |
| `provider`, `model` | str | From the settings |
| `data_latest_month` | str \| null | Last month of the server's data, from the warm-up |
| `question` | str | The question, cut at 200 characters (the longest eval question has 96) |
| `question_chars` | int | Length of the whole question |
| `question_truncated` | bool | Whether the question was cut |
| `question_sha256` | str | First 16 hex characters of the whole question's SHA-256, to count repeated questions without storing them |
| `language` | `"pt"` \| `"en"` | Detected language |
| `tool_calls` | list | Every call the model asked for: the executed ones in order, then the ones refused by a cap or by final mode. Each item has the fields below. |
| `tool_calls[].name` | str | anp-mcp tool or `calculate` |
| `tool_calls[].status` | str | `ok`, `tool_error`, `timeout`, `transport_error` or `not_executed` |
| `tool_calls[].seconds` | float | Duration of the call. The calculator's includes building its sources; a refused call is 0.0. |
| `tool_calls[].arg_keys` | list[str] | Sorted argument names. Never their values, which can be the user's words. |
| `tool_calls[].error` | str | Only when `status != ok`: the first 120 characters of the result text, written by the server or the agent, not by the user |
| `counts.llm_calls` | int | LLM calls |
| `counts.tool_calls` | int | anp-mcp calls admitted by the cap |
| `counts.calculator_calls` | int | Calculator calls admitted by the cap |
| `counts.tool_errors` | int | Executed calls whose status is not `ok` |
| `counts.not_executed` | int | Calls refused by a cap or by final mode |
| `counts.duplicate_tool_calls` | int | Calls that repeat the exact name and arguments of an earlier call of the same request, executed or refused. Argument order does not matter; any other difference does. Compared in memory; only the count is logged. |
| `tokens.input`, `.output`, `.cache_read`, `.cache_write` | int | Sum over the LLM calls |
| `tokens.total` | int | `tokens_used`, the number the budget counts |
| `usd` | float | `usd_used` (0.0 for a model without a price) |
| `latency_s.total` | float | Wall clock inside `answer()`, including errors and timeouts |
| `latency_s.llm` | float | Sum of the LLM calls |
| `latency_s.tools` | float | Sum of `tool_calls[].seconds` |
| `latency_s.guardrail` | float | Guardrail node and redaction node |
| `latency_s.other` | float | The rest: the graph, `finalize` (footer and its own check), the emergency answer, and an LLM call that failed or was cut by the timeout. The parts are floored and the total ceiled to the millisecond, so `llm + tools + guardrail + other == total`. |
| `timeout_s` | float \| absent | The time this question was given. `question_timeout_s` from the CLI and the evals; on Lambda, what was left before API Gateway's 29 s (or the function's timeout), less a 1.5 s margin, at most 25 s. Below 25 on Lambda: a question after a cold start. 0 or less: no time was left on arrival, and no LLM was called. Absent from lines written before it was added. |
| `guardrail.checks` | int | Drafts checked |
| `guardrail.first_draft_flagged` | 1 \| 0 \| null | 1 if the first draft had a number without a source. null if no draft was checked (no LLM answer, server unavailable, error). `avg()` gives the rate. |
| `guardrail.ungrounded_first` | int | Numbers without a source in the first draft |
| `guardrail.regenerated` | bool | Whether one regeneration was asked for |
| `guardrail.unconfirmed` | int | Numbers removed from the final answer as unconfirmed |
| `status` | str | `answered`, `redacted`, `budget_reached`, `tool_unavailable` or `error` |
| `budget_reached` | bool | `status == "budget_reached"` |
| `token_limited` | bool | The token limit shaped the answer |
| `no_llm` | bool | No LLM call fitted: the deterministic answer from the tool results |
| `error_kind` | str \| null | `timeout`, `recursion_limit` or `exception`. A `timeout` after tool results came back has status `budget_reached` (the emergency answer); without them, `error`. |
| `error` | str \| null | Error text, cut at 200 characters |
| `answer_chars` | int | Length of the final answer |
| `notices` | int | Notices above the sources footer |

**Not in the line:**
- **The answer, the drafts and the ungrounded spans as text:** their size, and the operation
  needs only `answer_chars` and the counts. The evals keep the full text.
- **Tool results:** up to 6 KB each, and the data are public and reproducible.
- **Tool argument values:** search text comes from the user. Only `arg_keys` is logged.
- **Prompts and messages:** `agent_version` and `agent_commit` already identify them.
- **API keys, HTTP headers, IP addresses and user identity:** the record is built only from
  the agent's state, which holds none of them. Who sent a request is API Gateway's concern,
  not the agent's.

**Not in v1, `limit_hit`.** The final state shows which caps were reached, but not which one
ended the request when more than one was:
- a refused call may have been refused by its cap, or by final mode that the token limit had
  already started;
- the state keeps no order between those events.

A single value could therefore be wrong. Until a v1 field records the cause where it
happens, these fields say what is known: `budget_reached`, `token_limited`, `counts`,
`counts.not_executed`, and the `not_executed` items in `tool_calls`.

**No line is written** when a `CancelledError` or another `BaseException` passes through
`answer()`, as when the process is being stopped.

## Example

The line below came from `tests/fake_server.py` over MCP and a scripted LLM with an
artificial 0.4 s per call. Nothing went over the network. The calls were:
1. `echo` succeeds;
2. `fail` errors;
3. the same `echo` again, which counts as 1 duplicate.

The first draft states "35%", which has no source, so the agent regenerates once. The second
draft states "40%", also without a source, and that number is removed.

```json
{"schema":"request-log/v1","request_id":"9c6cf84d-ac93-41d4-8d04-1fa140da5761","started_at":"2026-12-03T19:24:45.128Z","agent_version":"0.1.0","agent_commit":null,"provider":"anthropic","model":"claude-haiku-5-5","data_latest_month":"2026-09","question":"Quanto Búzios produziu em setembro de 2026, e que parcela do pré-sal isso representa?","question_chars":85,"question_truncated":false,"question_sha256":"78a2df0bbc3ea959","language":"pt","tool_calls":[{"name":"echo","status":"ok","seconds":0.005,"arg_keys":["text"]},{"name":"fail","status":"tool_error","seconds":0.011,"arg_keys":["text"],"error":"Error executing tool fail"},{"name":"echo","status":"ok","seconds":0.004,"arg_keys":["text"]}],"counts":{"llm_calls":4,"tool_calls":3,"calculator_calls":0,"tool_errors":1,"not_executed":0,"duplicate_tool_calls":1},"tokens":{"input":4000,"output":400,"cache_read":0,"cache_write":0,"total":4400},"usd":0.0006,"latency_s":{"total":1.667,"llm":1.623,"tools":0.02,"guardrail":0.003,"other":0.021},"guardrail":{"checks":2,"first_draft_flagged":1,"ungrounded_first":1,"regenerated":true,"unconfirmed":1},"status":"redacted","budget_reached":false,"token_limited":false,"no_llm":false,"error_kind":null,"error":null,"answer_chars":263,"notices":1}
```

## Logs Insights queries (for the stage 4 dashboard)

These queries have not yet been run on a real log group. Stage 4 validates them before the
dashboard is built.

```
# 1. Cost per day
filter schema = "request-log/v1"
| stats sum(usd) as usd, count(*) as requests by bin(1d)

# 2. Total latency per hour: p50, p95, max
filter schema = "request-log/v1"
| stats pct(latency_s.total, 50) as p50_s, pct(latency_s.total, 95) as p95_s,
        max(latency_s.total) as max_s, count(*) as requests by bin(1h)

# 3. Guardrail rate on the first draft, per day (drafts checked only)
filter schema = "request-log/v1" and guardrail.checks > 0
| stats avg(guardrail.first_draft_flagged) as flagged_rate, count(*) as drafts by bin(1d)

# 4. Questions with a reduced deadline (after a cold start), per day
filter schema = "request-log/v1" and ispresent(timeout_s)
| stats sum(timeout_s < 25) as reduced, sum(timeout_s <= 0) as none_left,
        min(timeout_s) as min_s, count(*) as requests by bin(1d)
```

The log group (`/aws/lambda/anp-agent-ask`) and its 30-day retention are set in `infra/template.yaml`.
