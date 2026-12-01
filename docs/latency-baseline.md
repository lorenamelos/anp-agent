# Latency baseline (agent `567640b`)

Measured on 2026-12-01 from existing data and local runs. No call to the Anthropic API was
made for this document. It decides one thing: whether the agent fits behind API Gateway
(REST), whose integration timeout is 29 s by default.

## Method

**Sources.** The final eval runs on agent commit `567640b` (anp-mcp `a313249`, dataset
`v2026.09`, solver `claude-haiku-5-5`), in `agent_evals/results/` (not committed):

| File | Instrument | Answers |
|---|---|---|
| `20261125T000219Z_agent_v3_claude-haiku-5-5_final.jsonl` | v3 (anp-mcp's 21 cases × 3) | 63 |
| `20261125T002230Z_agent_agent-v1_claude-haiku-5-5_final.jsonl` | agent-v1 (the agent's 14 cases × 3) | 42 |

Both files were checked before use: line counts as above, one instrument and
`agent_commit = 567640b` on every line, `seconds` on every line, each case × repeat once.

**What `seconds` measures.** The wall-clock time of one `answer()` call in
`run_agent_evals.py` (`time.monotonic()`, rounded to 0.1 s): the graph from the question to
the final text, so every LLM call, every tool call, the guardrail and any regeneration.
Questions ran one at a time against one long-lived anp-mcp server.

**What it does not measure.**
- The network a Lambda would use. The LLM calls went from a home connection in Brazil to the
  Anthropic API, and the tool calls' Hugging Face Hub checks (below) went from there as well,
  not from AWS us-east-1.
- Server start: the server was already up. It is measured separately below.
- Grading, API Gateway, the Lambda runtime and its cold start.

**Statistics.** `agent_evals/latency_report.py`: percentiles with numpy, method `linear`;
the 95% interval of the p95 is a percentile bootstrap (10,000 resamples, seed 0), done two
ways. **By case** draws cases with replacement and keeps the three repeats of each drawn case
together. **By answer** draws single answers. The by-case interval is the honest one: the
three repeats of a case share the question and the tool path, so they are not three
independent samples, and resampling answers treats them as if they were, which makes the
interval too narrow. The by-answer interval is shown only for comparison. The two instruments are pooled for latency only. Pooled numbers are never an
accuracy figure.

```bash
uv run python -m agent_evals.latency_report agent_evals/results/20261125T000219Z_agent_v3_claude-haiku-5-5_final.jsonl agent_evals/results/20261125T002230Z_agent_agent-v1_claude-haiku-5-5_final.jsonl
uv run python -m agent_evals.measure_startup -n 5 --replay <the same two files>
HF_HUB_OFFLINE=1 uv run python -m agent_evals.measure_startup -n 5 --replay <the same two files>
```

## Seconds per answer

| Set | n (cases) | p50 | p90 | p95 | p95 95% CI, by case | p95 95% CI, by answer | max |
|---|---|---|---|---|---|---|---|
| v3 | 63 (21) | 5.3 | 7.8 | 8.8 | 7.1–10.0 | 7.7–10.0 | 11.0 |
| agent-v1 | 42 (14) | 6.4 | 13.5 | 16.0 | 11.3–23.6 | 12.7–23.6 | 23.8 |
| pooled (latency only) | 105 (35) | 5.5 | 11.2 | 13.3 | 8.7–18.7 | 11.0–16.1 | 23.8 |

| Over | v3 | agent-v1 | pooled |
|---|---|---|---|
| > 20 s | 0/63 | 1/42 (2.4%) | 1/105 (1.0%) |
| > 25 s | 0/63 | 0/42 | 0/105 |
| > 29 s | 0/63 | 0/42 | 0/105 |

**Status.** v3: 63/63 `answered`. agent-v1: 35/42 `answered`, 7/42 `budget_reached`. No
`error`, so no answer reached `question_timeout_s` (120 s): 0/105.

**Time grows with LLM calls** (pooled, n = 105):

| llm_calls | n | median s | max s |
|---|---|---|---|
| 1 | 10 | 2.3 | 2.6 |
| 2 | 28 | 4.2 | 6.3 |
| 3 | 33 | 5.6 | 23.8 |
| 4 | 26 | 7.1 | 13.5 |
| 5 | 3 | 9.6 | 10.0 |
| 6 | 4 | 11.2 | 14.0 |
| 7 | 1 | 11.5 | 11.5 |

Distributions of answers, pooled, n = 105:
- `llm_calls`: 1: 10, 2: 28, 3: 33, 4: 26, 5: 3, 6: 4, 7: 1.
- `tool_calls_used`: 0: 10, 1: 32, 2: 44, 3: 5, 4: 8, 6: 6.
- `calculator_calls_used`: 0: 68, 1: 17, 2: 13, 3: 3, 4: 4.

The latency report prints the same tables for each instrument separately.

**The five slowest** (all agent-v1):

| case | repeat | s | status | llm_calls | tools called | regenerated |
|---|---|---|---|---|---|---|
| a05 | 1 | 23.8 | budget_reached | 3 | top_changes×2, search_field_groups×4 | no |
| a05 | 0 | 19.3 | budget_reached | 3 | top_changes×2, search_field_groups×4 | no |
| a05 | 2 | 16.1 | budget_reached | 3 | search_field_groups×4, top_changes×2 | no |
| a03 | 0 | 14.0 | budget_reached | 6 | search_field_groups×2, field_group_production×2, calculate×4 | yes |
| a02 | 2 | 13.5 | budget_reached | 4 | top_changes, search_field_groups×5 | no |

a05 is the case built to need more calls than the cap allows. Its tail does not come from
many LLM calls. It comes from long outputs, 2,600–3,200 output tokens per answer against a
pooled median of 647, written over large `top_changes` results (`n` = 30–50).

## Server start (the future cold start), no LLM

`agent_evals/measure_startup.py` used 5 new processes with the Hugging Face cache already warm
and no `ANTHROPIC_API_KEY` in the environment. (a) is `import anp_agent.graph`. (b) is
`AnpToolbox.start` until it yields: the anp-mcp subprocess, MCP initialize, `list_tools`, the
dataset read and the warm-up call.

| Step | Hub checks on (default) | `HF_HUB_OFFLINE=1` |
|---|---|---|
| (a) import, median (min–max) | 0.35 s (0.23–0.36) | 0.21 s (0.20–0.29) |
| (b) start to warm-up done, median (min–max) | 1.31 s (1.19–1.71) | 0.30 s (0.30–0.32) |

The two Hub-on runs differ in (a) (0.35 s and 0.21 s medians): that step does not touch the
network, so the difference is noise on this machine. The dataset at `v2026.09` (commit
`e83bdcf`) is 842,319 bytes (0.80 MiB) in the HF cache. These numbers are from a laptop with
a warm OS file cache. A Lambda cold start also loads the runtime and the package from cold
storage, so they are a lower bound.

## Tool time: what the files lack, and a direct measurement

The JSONL files do not carry:
- **Time per tool call.** `ToolRecord.seconds` exists in `tool_records`, but `as_run()` keeps
  only name, args, result and `is_error`.
- **Time per LLM call.** `llm_log` keeps tokens and mode per call, not duration.

So the LLM vs tool split cannot be read from the files. Two estimates exist without changing
code:

1. **Replay.** `measure_startup.py --replay` sent the 203 recorded anp-mcp calls of both
   files (the calculator runs in-process and is skipped) to a local server, one at a time,
   × 5 processes. Status matched the records: the same 4 calls failed each time (3
   `national_production` with `frequency: year`, 1 call to a tool `ratio` that does not
   exist).

   | Tool | n | p50 s, Hub checks on | p95 s, Hub checks on | p50 s, `HF_HUB_OFFLINE=1` |
   |---|---|---|---|---|
   | search_field_groups | 475 | 0.855 | 1.325 | 0.024 |
   | field_group_production | 265 | 0.838 | 1.209 | 0.021 |
   | national_production | 145 | 0.850 | 1.247 | 0.026 |
   | top_changes | 80 | 0.891 | 1.435 | 0.023 |
   | national_reconciliation | 45 | 0.893 | 1.410 | 0.026 |

   anp-mcp opens a new DuckDB connection on every tool call, and `hf_hub_download` checks
   each dataset file's revision on the Hub each time (HEAD requests, visible in
   `logs/anp-mcp.stderr.log`). With the cache warm, almost all of a tool call's time is those
   network checks, about 35 times the query itself.
2. **Fit.** A least-squares fit of `seconds` on LLM calls, output tokens and anp-mcp calls
   (pooled, R² = 0.96) gives about 0.79 s per anp-mcp call, close to the replay's 0.85 s. It
   also gives about 0.0045 s per output token, roughly 220 tokens/s. The terms are
   correlated, so treat these as rough values.

Multiplying each answer's anp-mcp calls by 0.85 s puts tool time at about **26% of
`seconds`** (v3: 87.5 of 339.0 s; agent-v1: 85.0 of 323.4 s). The remaining ~74% is LLM time
and graph overhead, which these files cannot separate. In a05, 6 tool calls account for
about 5 s of its 16–24 s.

Per-call LLM and tool durations belong in the observability stage. This document changes no
code.

## Limits

- n is small: 105 answers from 35 questions. The three repeats of a case are not
  independent: a05 supplies the three slowest answers in agent-v1. The by-case bootstrap
  accounts for that, but with 14–35 cases its intervals are still rough.
- Network: the LLM calls went from Brazil, not us-east-1. The tool calls' Hub checks went from
  the same place, and from a Lambda they would cost a different amount.
- One evening (2026-11-25, UTC), sequential questions, one machine. API load at other times
  is not sampled.
- `seconds` is rounded to 0.1 s.

## Decision rule (fixed before measuring)

| Result | Architecture |
|---|---|
| p95 ≤ 20 s and max ≤ 27 s | synchronous, REST API + Lambda, default 29 s timeout |
| p95 ≤ 20 s, tail above 27 s | synchronous + (a) raise the integration timeout through a quota request or (b) `question_timeout_s` ~25 s in the Lambda with the existing emergency answer |
| p95 > 20 s | asynchronous (POST creates a job, GET polls), or a quota increase if only slightly above |

**Applies: row 1.** Pooled p95 = 13.3 s (n = 105 from 35 cases; 95% CI by case 8.7–18.7 s) ≤ 20 s, and
max = 23.8 s ≤ 27 s. Each instrument alone gives the same row: v3 p95 8.8 s, max 11.0 s
(n = 63); agent-v1 p95 16.0 s, max 23.8 s (n = 42).

Facts that weigh on this choice:
- The pooled by-case interval stays below 20 s (upper bound 18.7 s). agent-v1's interval
  reaches 23.6 s by either method, above 20 s. For the multi-step questions,
  n = 42 cannot rule out a p95 above the threshold.
- The maximum leaves 3.2 s below 27 s and 5.2 s below 29 s. It comes from one case (a05),
  and it was measured from Brazil.
- No answer came near the 120 s `question_timeout_s`. Inside a 29 s integration, that
  timeout would never fire before API Gateway cuts the request.
- About 0.85 s of every anp-mcp call is Hub revision checks. Cold start (b) also drops from
  1.3 s to 0.3 s without them.
