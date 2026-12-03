# ADR 0002: request logging

Status: accepted, 2026-12-03.

## Context

The agent is going behind API Gateway and Lambda (stage 3). There, the logs are the only
view of what each request cost, how long each stage took, what the guardrail did and why a
request failed. The stage 4 dashboard needs stable fields to query.

Some of this was already in the agent's state:
- `llm_log`: tokens per LLM call;
- `tool_records[].seconds`: the anp-mcp calls;
- the guardrail reports;
- the budget flags.

Other things were missing:
- how long each LLM call took;
- how long the guardrail and the redaction took;
- the calculator's time, which was recorded as 0.0;
- the total time inside the agent;
- a request id.

Stage 0 could only estimate the split between LLM and tools (about 26% tools).

## Decision

**What is recorded.** One structured JSON line per call to `answer()`, with a versioned
schema (`request-log/v1`), described in [docs/observability.md](../observability.md):
- `answer()` returns the record and emits it on the `anp_agent.request` logger;
- the Lambda writes it to stdout;
- CloudWatch Logs keeps it;
- Logs Insights queries it for the dashboard.

There is no new dependency and no external service. The answers, prompts, tools and limits
are unchanged: the request log only reads the state, plus timing fields that nothing else
reads.

**Timing points:**
- around the LLM call in the `agent` node (`llm_log[].seconds`);
- in the calculator;
- in the guardrail and redaction nodes (new state fields `guardrail_seconds` and
  `redact_seconds`);
- in `answer()`, the total.

The anp-mcp calls were already timed by the MCP client.

**Robustness:**
- If building the record fails, a minimal record with `log_error` is emitted instead. A
  logging bug never breaks an answer.
- The library configures no handler, only a `NullHandler`.

**Privacy:**
- the question is cut at 200 characters, plus a hash;
- tool arguments appear as names only;
- tool error text, which comes from the server or the agent, is cut at 120 characters;
- no answer text, tool results, prompts or credentials.

**Evals.** The eval records gain the same record as `request_log`. The instrument does not
change: the cases, ground truth and grader are the same, and so is the text the grader reads.

## Alternatives

| Alternative | What it adds | When it becomes worth it |
|---|---|---|
| **Embedded Metric Format (EMF)** | CloudWatch metrics from the same log line, through an added `_aws` block. This is additive, so v1 stays compatible. | When alarms on latency, cost or error rate are needed, or when Logs Insights' cost per GB scanned starts to matter. Each combination of metric and dimensions is billed per month, so dimensions should stay few. A likely next step after the stage 4 dashboard. |
| **AWS X-Ray** | A trace across API Gateway, Lambda and the outgoing HTTP calls, cold start included | When there are several services or hops. With one function, the line already splits latency by stage. Active tracing on the Lambda, for its cold start segment, is cheap enough to try in stage 3. |
| **OpenTelemetry (ADOT)** | Vendor-neutral traces and metrics | When leaving AWS or sending to more than one backend. Today the ADOT layer would add cold start time and memory for no gain. |
| **Langfuse** (or another LLM observability service) | Full prompts, completions and tool traces per request, sessions, user feedback, evals on live traffic | When prompts are iterated against production traffic, or when there is user feedback to collect. The price is storing the full content, which is a privacy question, plus an external or self-hosted service. Until then, the eval JSONL already keeps the full trace of every case of the instrument. |

## Consequences

**The field names are a contract.** Adding an optional field keeps v1. Renaming a field,
removing one or changing its meaning makes v2, and the dashboard's queries filter on
`schema`.

**Known gaps in v1:**
- The time of an LLM call that failed, or was cut by the timeout, falls into
  `latency_s.other`. `error_kind` says why.
- No line is written when a `BaseException`, such as a cancellation, passes through
  `answer()`.
- `limit_hit` is not in v1. When more than one cap is reached in a request, the final state
  does not show which one ended it, so a single value could be wrong. Recording the cause
  where it happens would be an additive field.

**Volume and cost.** About 1.2 KB per request. CloudWatch Logs ingestion and storage at this
project's volume are negligible.

**Correlation.** `request_id` ties a log line to a Lambda invocation, and an eval record to
its run, case and repeat.
