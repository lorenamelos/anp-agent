# ADR 0001: evals gate in CI

Status: accepted, 2026-12-01. Not yet run on GitHub.

## Context

The agent's quality is measured by two eval instruments. Each instrument includes its cases,
its ground truth and its grader (Sonnet 5.5):
- **v3**: anp-mcp's 21 cases, vendored.
- **agent-v1**: the agent's own 14 cases, a01–a14.

Until now these ran by hand, and nothing stopped a change to the code, the prompts, the
tools, the instrument or the dependencies from lowering quality before it reached `main`.
The existing CI (`ci.yml`: ruff and the offline tests) makes no API call.

The baseline is the final runs on agent commit `567640b` (2026-11-25), committed in
`agent_evals/baselines/`:

| Instrument | Passed | Cost (solver + grader) |
|---|---|---|
| v3 | 62/63 (98%) | US$ 0.54 |
| agent-v1 | 35/42 (83%) | US$ 0.41 |

The grader is about 92% of that cost. The failures concentrate in cases with known defects
(README, "Known limits").

## Decision

A workflow, `.github/workflows/evals.yml`, runs real evals. `agent_evals/gate.py` decides
green or red. Its rules, cases and cost caps are in `agent_evals/gate_cases.yaml`.

**Pull requests to `main`.** The evals run when the PR touches any of:
- `src/`;
- `agent_evals/`;
- `vendor/` or `.gitmodules`;
- `pyproject.toml` or `uv.lock`;
- the workflow itself.

The run uses a subset of 10 cases × 1 repeat:
- v3: q01, q05, q08, q11, q17.
- agent-v1: a04, a07, a11, a12, a14.

The cases come only from those that passed 3/3 in the baseline, and they cover these
categories:
- lookup;
- old names;
- ranking;
- multi-step;
- reconciliation;
- national aggregation;
- refusal;
- over-refusal;
- grounded derivation;
- missing field.

A case that fails is retried once, alone. The check is red if any case fails twice.

Assuming independent answers, the false alarm per PR depends on the per-answer failure rate
p of a stable case:

| p | without retry | with retry |
|---|---|---|
| 1% | 9.6% | 0.1% |
| 2% | 18.3% | 0.4% |

At p = 11.4%, the 95% Wilson upper bound for 0 failures in the 30 baseline answers of these
cases, the false alarm is 70% without retry and 12% with it.

The price of the retry is sensitivity. A case that regresses to a 50% failure rate is caught
only 25% of the time. The subset catches breakage; subtle regressions are left to the full
suite.

**Full suite.** It is started by hand (`workflow_dispatch`) and runs every case with 3
repeats and no retry. The thresholds come from the binomial distribution with p equal to the
baseline pass rate. Each instrument is green at the largest threshold whose false alarm is at
most 5%:

| Instrument | Green at | False alarm | Power |
|---|---|---|---|
| v3 | ≥ 60/63 | P(≤ 59) = 1.8% | 89% at a true pass rate of 90% |
| agent-v1 | ≥ 31/42 | P(≤ 30) = 3.8% | 64% at 70%, 96% at 60% |

Failures cluster by case, so the real false alarm is higher than the binomial one.

**Two kinds of red, reported apart:**
- **Regression:** the grader, or the harness's tool check, failed an answer.
- **Infrastructure failure:** one of the following happened:
  - a runner exited non-zero;
  - an answer ended in `error` or `tool_unavailable`;
  - the grader gave no verdict;
  - answers are missing, because `--max-usd` cut the run or the runner stopped;
  - a result file cannot be read.

Every failure is still read by hand before any label is counted. The gate only decides green
or red.

**Mechanics:**
- `pull_request` only, never `pull_request_target`.
- A `changes` job always runs. It diffs the PR against its base, using the full history.
- A `gate` job always runs and is the single required check. It is:
  - green when nothing relevant changed, or when the evals passed;
  - red when `changes` failed, when the evals failed or were cancelled, or when the PR
    comes from a fork.

  Forks receive no secret, and the message says what to do. A `paths:` filter on the
  trigger would leave a required check pending forever.
- The key is `ANTHROPIC_API_KEY`, kept in a GitHub Environment named `evals`. Only the two
  steps that call the runner receive it.
- The actions are pinned to full commit SHAs, with the release tag in a comment.
- Checkouts do not keep the GitHub token (`persist-credentials: false`).
- A new push to a PR cancels the previous run.
- The jobs time out after 15 min (subset) or 45 min (full).
- The Hugging Face cache is kept between runs, keyed by the dataset revision.
- The JSONL files are kept as artifacts for 30 days. The summary goes to the job summary:
  - one table per instrument, never mixed;
  - totals with denominators;
  - cost split into solver and grader;
  - "passed on retry" marked.
- The runner is unchanged and is called once per instrument, plus once per instrument that
  needs a retry. `gate.py args` and `gate.py retry-args` supply its arguments.
- `HF_HUB_OFFLINE` stays off, as in the baseline runs.

**Rebaselining.** After the agent's fixes, a full suite on `main` becomes the new baseline.
The subset and the thresholds are then recalculated from it in a PR of its own, which
updates `gate_cases.yaml` and the files in `agent_evals/baselines/`. `tests/test_gate.py`
recomputes both from the committed files. A new solver model, a new grader or a new
instrument also needs a new baseline.

## Alternatives

- **Run everything on every PR** (105 answers): about US$ 0.95 and about 16 min per run, with
  thresholds that tolerate known noise. That is 12 times the cost of the subset, and slow
  enough to discourage small PRs. It is kept as the manual full suite.
- **A cheaper grader** (for example Haiku grading Haiku): it would cut about 90% of the
  cost. The grader is part of the instrument, though, so this means a new instrument, a new
  baseline, and losing comparability with anp-mcp's v3 runs. Rejected for now.
- **No gate** (evals by hand, as before): it costs nothing, but nothing enforces it, and the
  final runs already showed regressions between iterations.

## Consequences

- Changes to `main` go through pull requests. A ruleset requires the `test` (CI) and `gate`
  (Evals) checks and blocks force pushes. Direct pushes end, including for docs. A docs-only
  PR passes in seconds: the evals are skipped and `gate` is green.
- Since PR #9 the ruleset also requires `image-gate` (Image), built the same way
  ([ADR 0004](0004-image-checks-in-ci.md)).
- A PR that edits `evals.yml` runs its own version of the workflow, so it could weaken the
  gate. Review it as such.
- One key, in its own Anthropic workspace with a monthly spend limit. That limit is the real
  ceiling. `--max-usd` caps each runner call:

  | Runner call | `--max-usd` |
  |---|---|
  | subset | 0.15 |
  | retry | 0.05 |
  | full suite, v3 | 1.00 |
  | full suite, agent-v1 | 0.80 |

  A cut run is red as an infrastructure failure, never green.
- The subset cannot detect regressions in the cases left out of it. They are run only by the
  full suite:
  - a01, a02, a03 and a05, which have known defects;
  - a10, at 2/3;
  - q10, which failed once on a wrong grader label.

## Cost

| Item | Per run | Per month (10 gated PRs, 2 full suites) |
|---|---|---|
| Subset (10 answers) | US$ 0.078 (solver 0.008, grader 0.070) | US$ 0.78 |
| Retries | under US$ 0.01 expected | under US$ 0.05 |
| Full suite (105 answers) | US$ 0.95 | US$ 1.90 |
| **Total** | | **about US$ 2.7** |

With 3 pushes per PR, the total is about US$ 4.3 a month. A subset job takes about 4 min,
setup included.
