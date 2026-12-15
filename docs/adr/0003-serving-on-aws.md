# ADR 0003: serving on AWS

Status: accepted, 2026-12-03. Deployed to us-east-1 on 2026-12-04; measured on Lambda
below. The per-request deadline was added on 2026-12-05. Redeployed on 2026-12-10
(`687af54`, see "Redeploy of 2026-12-10").

## Context

Until now the agent ran only from the CLI and the eval harness. Stage 3 puts it behind an HTTP
endpoint. Two costs matter:
- **AWS:** small, and covered by the account's credits for now.
- **Anthropic:** every question calls Claude and is billed to the Anthropic account. An
  endpoint without a key would be an open card.

So the design starts from cost protection, in layers, and from the latency measured in
stage 0 ([latency-baseline.md](../latency-baseline.md)): p50 5.5 s, p95 13.3 s (95% CI by
case 8.7–18.7 s), max 23.8 s, n = 105 answers. No answer was over 25 s.

## Decision

**API Gateway REST API + Lambda (container image, arm64), deployed with AWS SAM.**

- **One route.** `POST /ask` with `{"question": "..."}`, Lambda proxy integration.
- **Synchronous.** API Gateway's default integration timeout is 29 s, so:
  - the question's own limit is at most 25 s (`ANP_AGENT_QUESTION_TIMEOUT_S`), and less
    after a cold start (see "The question's time after a cold start");
  - the Lambda timeout is 28 s.

  When the time runs out after some tool results came back, the answer is the deterministic
  list of the values obtained (PR #4).
- **Native handler** (`src/anp_agent/aws_lambda.py`), with no web framework. Across warm
  invocations it keeps:
  - one event loop;
  - one anp-mcp subprocess with its MCP session;
  - one LLM client;
  - the prices.

  A new server is started if the old one was given up.
- **The data are inside the image.** The three dataset files are fetched at build time, at a
  pinned commit of `lorenamelos/anp-oil-production` (tag `v2026.09`). anp-mcp reads them
  from `ANP_MCP_DATA_DIR`, so at run time there is no Hugging Face client, cache or network.
  `HF_HUB_OFFLINE=1` stays on as a safety net. Only `/tmp` is writable.
- **The secret is in SSM Parameter Store.** SecureString, standard tier, `alias/aws/ssm`,
  created by hand. The template only names it.
  - The function may only `ssm:GetParameter` on that one ARN.
  - The key is read once per execution environment and passed to the client. It never
    enters the environment, the template, the repository or a log line.
  - A logging filter replaces it, should it ever appear in a message.
  - With the parameter's name set, `ANTHROPIC_API_KEY` is ignored. Without any key, or with
    an empty one, the init fails with a clear message (ADR 0004).
  - The anp-mcp subprocess gets no `AWS_*` variables.
- **Two stacks.**
  - `anp-agent-ecr` (`infra/ecr.yaml`): the image repository. It keeps the 10 newest images
    (3 until 2026-12-14; ADR 0005) and empties itself on delete.
  - `anp-agent` (`infra/template.yaml`): the rest.

  The function needs an image in the repository before it can be created.
- **Request log.** The request-log/v1 line goes to stdout, alone on its line
  ([observability.md](../observability.md)). It goes to an explicit log group with 30-day
  retention.
- **Tags.** `project=anp-agent` on every resource that takes tags, in us-east-1.

### Cost ceiling, in layers

| Layer | Limit |
|---|---|
| API key | `x-api-key` required; no key gives 403 from API Gateway, and the Lambda does not run |
| Throttle | 1 request/s, burst 2, on the usage plan and on the stage |
| Concurrency | 3 reserved executions: a hard cap on questions at once. The excess is rejected before the Lambda runs. |
| Quota | 100 requests per day on the key |
| Per question (R4) | 40,000 tokens, 10 LLM calls, 6 anp-mcp calls, 25 s (less after a cold start) |
| Anthropic workspace `anp-agent-api` | US$ 5 per month spend limit, separate from CI |
| AWS budget `anp-mlops-monthly` | US$ 25 per month; it only alerts |

**Cost per question (Haiku 5.5, vendored `pricing.yaml`):**
- **Worst case under R4:** US$ 0.0127. That is 20,480 output tokens (10 calls × 2,048) plus
  19,520 tokens at the dearest input price (cache write).
- **Measured mean (solver only):**
  - US$ 0.00068 per answer on v3 (63 answers);
  - US$ 0.00102 per answer on agent-v1 (42 answers).

**Per day at the quota (100 questions):**
- at most US$ 1.27;
- typically about US$ 0.08.

The workspace limit is the hard stop for a month.

**AWS:**
- **Idle:** the ECR image, about 0.3 GB compressed, at US$ 0.10 per GB-month, is under
  US$ 0.10 per month. Nothing is billed by the hour.
- **Per question:** about US$ 0.00009 (Lambda at 1 GB for about 6.5 s, plus API Gateway).
  The Anthropic call is about 90% of a question's cost.

### Measured locally

On the image run with `--read-only --tmpfs /tmp` and the base image's runtime interface
emulator (Apple Silicon, arm64):
- **Image:** about 0.8 GB unpacked, about 280 MB compressed.
- **Init:** 1.0–1.1 s. That covers imports, prices and the client, starting anp-mcp, the MCP
  handshake and the warm-up call. Lambda's limit for the init phase is 10 s.
- **Read-only filesystem:**
  - nothing was written, not even to `/tmp`;
  - anp-mcp's stderr goes to the function's stderr.

### Measured on Lambda (2026-12-04, us-east-1, arm64)

**The first cold start of a new image passed API Gateway's limit.**
- `INIT_REPORT Init Duration: 9999.73 ms  Status: timeout`: the init passed Lambda's 10 s
  limit for the init phase.
- Lambda then ran the init again inside the invocation: `Duration: 18905.73 ms`.
- API Gateway answered 504 at about 30 s, although the function did finish (with the 400
  the request asked for; no LLM call).

The likely cause is the image itself: Lambda loads a new image's blocks from ECR on
demand, and none were cached yet.

**Cold starts after that, at 1024 MB.** Each was forced by changing the function's
description and back, then sending a body that is not JSON (400, no LLM call).

| # | Init Duration | Status | Max Memory Used |
|---|---|---|---|
| 1 | 5,571 ms | ok | 380 MB (37%) |
| 2 | 5,602 ms | ok | 381 MB (37%) |
| 3 | 5,611 ms | ok | 380 MB (37%) |

**Where the init's time goes.** The Lambda's log does not show it, so it was measured on
the same image run locally with `--cpus 0.58` (what 1024 MB gives on Lambda). The same
calls as the init were made, with a placeholder key and no network.

| Part | First run (cold file cache) | Warm file cache |
|---|---|---|
| import boto3 | 0.78 s | 0.09 s |
| import `anp_agent.aws_lambda` (langgraph, mcp, …) | 1.88 s | 0.71 s |
| settings, prices, LLM client | 1.32 s | 0.61 s |
| anp-mcp start and warm-up | 1.48 s | 0.55 s |
| **total** | **5.46 s** | 1.96 s |

The first local run matches Lambda's 5.6 s, and a cold start on Lambda always reads its
files for the first time. The time is spread across the parts, with no single bottleneck.
The image already ships compiled `.pyc` files (5,948 of 5,948). The SSM call is not in this
table.

**1769 MB (1 vCPU), tried and reverted.** The rule was fixed before measuring: keep it if
the init fell to 4 s or less; revert if it improved by less than 1 s.

| # | Init Duration | Status | Max Memory Used |
|---|---|---|---|
| 1 | 6,883 ms | ok | 380 MB |
| 2 | 6,440 ms | ok | 382 MB |
| 3 | 2,783 ms | ok | 382 MB |

- The median (6.44 s) was worse than at 1024 MB, and the mean (5.37 s) better by only
  0.2 s.
- The spread is wide. The change of memory likely placed the new environments where the
  image was not cached yet, as on the first cold start. With 3 cold starts per setting, the
  image cache and the CPU cannot be told apart, so the result is inconclusive.
- Reverted to 1024 MB by the rule. A drift check afterwards found the function in sync with
  the template.

**A warm question.** One real question (200, `answered`):
- `latency_s`: total 5.121 s, llm 3.809 s, tools 1.293 s. The first anp-mcp call of the
  process took 1.08 s.
- `Duration: 5124.77 ms`, `Max Memory Used: 401 MB` (39% of 1024 MB).
- US$ 0.000708, 10,039 tokens, 3 LLM calls.

**A new API key works about a minute after it is created.** Until then, API Gateway
answers 403 with the right key.

### The question's time after a cold start

API Gateway's 29 s count from the request's arrival, but a fixed 25 s question timeout
counts only from the end of the init. After a 5.6 s cold start, 5.6 + 25 = 30.6 s, past the
gateway. A long question would then:
- get API Gateway's generic 504, and lose the emergency answer;
- keep the Lambda running, and calling Anthropic, for up to 25 s more.

**Decision: a deadline per request** (`deadline()` in `src/anp_agent/aws_lambda.py`):

```
end      = min(requestTimeEpoch + 29 s, now + context.get_remaining_time_in_millis())
timeout  = min(end − 1.5 s − now, 25 s)
```

- Without `requestTimeEpoch` (a direct invocation), the Lambda's clock alone counts.
- The deadline is taken when the handler starts, before an init retried inside the
  invocation.
- A warm question keeps 25 s. After a 5.6 s cold start, it gets about 21.9 s.
- When the deadline passes, `answer()` gives the emergency answer from the tool results
  already obtained (200, `budget_reached`). Without tool results it gives our 504 JSON
  (`timeout`), and Anthropic is no longer called.
- With no time left on arrival, the graph does not run and no LLM is called.
- The time each question was given is logged as `timeout_s`, an optional request-log/v1
  field. Below 25 marks a question after a cold start.

**Alternatives:**
- **A fixed lower timeout,** 29 − Init − margin (about 20 s): it takes about 5 s from every
  question, warm ones included, which are most of them. It also does not cover an init over
  10 s.
- **Provisioned concurrency:** it removes cold starts, but costs about US$ 9 per month per
  environment kept warm. That is not worth it for 100 questions a day.

**Warm-up after each deploy** (`infra/warm.sh`):
- It fetches the API key without printing it and sends a body that is not JSON. The
  request starts an execution environment, whose init runs (SSM, imports, anp-mcp), and the
  function answers 400 `invalid_json` with no LLM call.
- It retries for up to 3 minutes on 403 (the key reaching the usage plan) and on 504 (the
  first cold start of a new image), and up to 3 times on 503 `service_unavailable` from the
  handler (each request retries the init). A 503 without that body comes from the
  infrastructure and fails at once, with the body shown.
- It succeeds only on 400 `invalid_json`. So it checks the path to the function: API key,
  usage plan, API and Lambda.
- **It proves the init completed** (SSM read, client built, anp-mcp started), **not that
  Anthropic accepts the key**; the real question proves that. Since PR #12, the handler
  checks the service before the body, so a failed init answers 503 to any request. Before,
  a failed init still gave 400 here.
- **Limit:** it warms one of up to 3 environments, and only until Lambda recycles it. It
  covers the first question after a deploy, not cold starts in general; the deadline does.

### Vulnerabilities in the image

**ECR scan on push** (basic scanning), of the first deployed image (`sha256:282a9564…`),
on 2026-12-04 at 18:45 UTC: 11 findings, all in operating-system packages of the Lambda
base image.

| Package | Version in the image | CVEs | Severity | Fixed in |
|---|---|---|---|---|
| rpm, rpm-libs | 4.16.1.3-29.amzn2023.0.9 | CVE-2026-95520 (7.1), CVE-2026-95521 (7.8) | 4 HIGH (2 CVEs × 2 packages) | 4.16.1.3-29.amzn2023.0.10 |
| sqlite-libs | 3.40.0-1.amzn2023.0.8 | CVE-2026-119371, -119372, -119373, -119375, -119376, -119378 (5.5–6.5); CVE-2026-119377 (3.3) | 6 MEDIUM, 1 LOW | 3.40.0-1.amzn2023.0.9 |

- The fixes come from the packages' changelogs in the Amazon Linux 2023 repository.
- The newest `public.ecr.aws/lambda/python:3.13`, published on 2026-12-05
  (`sha256:d140637e…`), still had the old versions. So a new base digest would not fix
  them.
- The rule was fixed before looking: a HIGH with a fix is fixed before the redeploy; the
  rest is recorded here.
- PR #7 upgraded the three packages to those exact versions in the final stage of the
  `Dockerfile`. The one line fixed the MEDIUM and LOW findings too, at no extra cost. PR #8
  replaced it with the rule below.
- All four HIGH findings are local (`AV:L`). `rpm` is the package manager and does not run
  on Lambda, and nothing in the agent imports `sqlite3`.

**Second scan, of the redeployed image** (`sha256:25d906f8…`, PR #7), on 2026-12-06 at
00:50 UTC: the 11 findings above were gone, and **38 new ones** were there, 15 of them HIGH.

| Package | Version in the image | Severity | Fixed in |
|---|---|---|---|
| krb5-libs | 1.21.3-8.amzn2023.0.2 | 9 HIGH | 1.21.3-8.amzn2023.0.3 |
| glibc, glibc-common, glibc-minimal-langpack, glibc-langpack-en | 2.34-231.amzn2023.0.6 | 4 HIGH (1 CVE × 4 packages) | 2.34-231.amzn2023.0.7 |
| gpgme | 1.23.2-182.amzn2023.0.1 | 1 HIGH | 1.23.2-183.amzn2023 |
| sqlite-libs | 3.40.0-1.amzn2023.0.9 | 1 HIGH | 3.40.0-1.amzn2023.0.10 |
| openssl-snapsafe-libs, openssl-fips-provider-latest | 1:3.5.8-1.amzn2023.0.4 | 16 MEDIUM, 6 LOW | 1:3.5.8-1.amzn2023.0.5 |
| libzstd | 1.5.5-1.amzn2023.0.1 | 1 MEDIUM | 1.5.7-2.amzn2023.0.1 |

**The vulnerability database changed, not the image.** The first image (`282a9564…`) has
the same versions of all these packages. The first scan ran against the database of
2026-12-04 at 18:45 UTC, the second against that of 2026-12-06 at 00:50 UTC, which knew
about these CVEs. So the image that was live before had them too; its scan just could not
see them. A clean scan is clean only for the database of its day.

**The rule since PR #8: the OS packages follow a fixed Amazon Linux 2023 release.**
- The final stage runs `microdnf --releasever=${AL2023_RELEASE} -y upgrade`. A release
  (e.g. `2023.12.20261204`) is a frozen snapshot of the repository, so the build stays
  reproducible.
- For each round of fixes, the release moves to the newest one: what
  `https://cdn.amazonlinux.com/al2023/core/mirrors/latest/` points to. It is a one-line
  change, and it goes through a PR like any other.
- This replaces the exact-version list of PR #7, which would grow with every advisory.
- Remove the step when the Lambda base image carries a release at least as new.

With `2023.12.20261204`, against the image of PR #7: 16 of 89 packages change, none is
added or removed.
- Fixed CVEs: the 38 findings above (krb5-libs, the four glibc packages, gpgme,
  sqlite-libs, the two openssl packages, libzstd).
- Beyond the 38:
  - curl-minimal and libcurl-minimal (0.4 → 0.5), a fix to the backport of CVE-2026-19931;
  - libgcc and libstdc++ (0.2 → 0.3), a tuning patch for Neoverse N1;
  - system-release and amazon-linux-repo-cdn, the release markers.
- libstdc++ is what duckdb, anp-mcp's query engine, links against.

**Python dependencies** (`pip-audit` 2.10.1, 2026-12-05, against the PyPI advisory
database): the packages the image installs from `uv.lock` (no dev group, with the `aws`
group), hashes required.
- 72 packages, **no known vulnerabilities**.
- Three entries of the export are for Windows or emscripten only (colorama, pywin32,
  httpx2-jsfetch) and are not in the image.
- anp-mcp is vendored, not on PyPI, so it was not audited.

**Limits:**
- ECR basic scanning sees only operating-system packages, never the Python packages in
  `site-packages`.
- ECR rescans only on push, so a vulnerability published later shows up at the next
  deploy.

Both are covered since PR #9 by the image checks in CI, on every PR that touches the image
and every week (ADR 0004). Their first run found 5 HIGH findings in the base image's pip,
which the `pip-audit` above could not see; the image no longer has pip.

**Third round, before the redeploy of PR #9 (2026-12-10).** ECR's scan on push of the
image built from `main` (`sha256:3b210e8f…`, `AL2023_RELEASE` 2023.12.20261204) found 5 HIGH
with a fix, published after the CI scan of the day before:

| Package | Version in the image | CVE | Fixed in |
|---|---|---|---|
| glibc, glibc-common, glibc-minimal-langpack, glibc-langpack-en | 2.34-231.amzn2023.0.7 | CVE-2026-136270 (7.8, `AV:L`; ALAS2023-2026-3597, 2026-12-09) | 2.34-231.amzn2023.0.8 |
| libyaml | 0.2.5-5.amzn2023.0.2 | CVE-2026-44842 (7.5; ALAS2023-2026-3601) | 0.2.5-5.amzn2023.0.3 |

- The CI scan of 2026-12-09 used a database from 13:20 UTC that day, before these
  advisories: the same lesson as the second round.
- The change set was deleted unexecuted, and `AL2023_RELEASE` moved to 2023.12.20261209,
  the newest release, which carries both fixes.
- **The image in production** (`sha256:0d61f019…`, `ecf72aa`), scanned with Trivy and the
  database of 2026-12-10, has these 5 **and** the 5 Python findings in the base image's pip
  (ADR 0004): 10 HIGH with a fix. The next deploy fixes both groups at once.

### Redeploy of 2026-12-10

Deployed from the maintainer's machine (`sam build`, a change set reviewed before it was
executed), as before. The API is still reached only with its key.

- **Commit** `687af54`. **Image**
  `sha256:bfdeec4dff4e2bebec5e62ffd1c80d7e4c106a13ff881ac259f521544b932a23`
  (`AL2023_RELEASE` 2023.12.20261209, no pip). Stack `UPDATE_COMPLETE` at 18:32 UTC.
- **ECR scan on push of that digest: 0 findings**, database of 2026-12-10. The image it
  replaced (`sha256:0d61f019…`) had 10 HIGH with a fix: 5 in OS packages (glibc, libyaml)
  and 5 in Python packages vendored in the base image's pip.
- **Cold start.** The first one of the new image passed the init phase's limit again:
  `INIT_REPORT Init Duration: 9999.80 ms Status: timeout`. Lambda ran the init again inside
  the invocation: `Duration: 7660.54 ms`, 383 MB. Unlike the first deploy (2026-12-04,
  18,905 ms), the retried init was short enough: the request ended in about 21 s, under API
  Gateway's 29 s, so there was no 504 and `infra/warm.sh` got its 400 on the first try. The
  first real question then found the environment warm (no `INIT` in its `REPORT`).
- **The 400 of the warm-up did not prove the init then:** the handler answered it before it
  used the service (changed in PR #12). The real question does.
- **Real question** ("Quanto Búzios produziu em setembro de 2026?"): 200 `answered`,
  `Duration: 4310.23 ms` in the `REPORT`, 401 MB, US$ 0.0007, 3 LLM calls and 2 tool calls.
  The key was read from SSM: the production path of the init is intact after the changes
  made for the CI smoke test (ADR 0004).

## Alternatives

| Decision | Chosen | Alternative, and when it becomes worth it |
|---|---|---|
| Entry point | REST API | **HTTP API:** about a third of the price per request, but no API keys or usage plans. Worth it with JWT auth (Cognito) or a custom authorizer that does the cost control. **Lambda Function URL:** free, but no throttling and no key. Worth it only behind CloudFront and WAF. |
| Mode | Synchronous | **Asynchronous:** POST creates a job, GET polls it, with SQS and DynamoDB behind. Worth it if the p95 goes over about 20 s, for longer answers (many fields, full series), or for streaming. |
| Handler | Native | **FastAPI + Mangum:** worth it with several routes, a generated OpenAPI document or middleware. For one route it only adds image size and cold start. |
| Secret | SSM SecureString, standard tier | **Secrets Manager:** US$ 0.40 per secret per month. Worth it with automatic rotation or cross-account access. |
| IaC | AWS SAM | **Terraform or CDK:** worth it with several providers, accounts or environments, or if the project grows past Lambda + API. |
| Deploy | From the maintainer's machine, short-lived credentials (`aws login`) | **CI with OIDC:** a role whose trust is limited to this repository and `main`. Worth it with frequent deploys, more than one person, or deploying after the evals gate. It needs an OIDC provider and a role in the account. |
| Data | Inside the image | **Downloaded to `/tmp` at init:** worth it for a large dataset, or one that changes without a new image. Today it would put the network and the Hub into the cold start. |
| Concurrency | Reserved, 3 | **Provisioned concurrency:** removes cold starts but is billed by the hour. Worth it only with steady traffic. |

## Consequences

**Known limits:**
- **No API Gateway access log.** It would need the account-level CloudWatch role for API
  Gateway, a setting for the whole account, not this stack. So the gateway's own rejections
  appear only in its CloudWatch metrics (`4XXError`, `Count`), never in the log group:
  - 403 for a missing or wrong key;
  - 429 for the throttle or the quota.

  Every request that reaches the Lambda has its request-log line.
- **Reserved concurrency of 3.** At 1 request/s and 6–13 s per question, a burst can find
  all 3 busy. The extra request is then rejected with an error from API Gateway, with no
  Anthropic cost. Effective throughput is about 0.4 questions per second.
- **The Anthropic spend limit gives 502.** When the workspace limit is reached, every
  question answers 502 `upstream_error` until the next month.
- **A cold start costs about 5.6 s** of the question's 29 s, and the first one of a new
  image can pass them (504 from API Gateway). The deadline per request and the warm-up
  after a deploy limit the effect; they do not remove it.
- **A cold start re-reads the key.** Each new execution environment reads it from SSM once.
  An SSM failure at init answers 503 `service_unavailable`, and init is retried on the next
  invocation.
- **The account is on the AWS Free plan.** It ends on 2027-05-23 or when the credits run out,
  whichever comes first. Then the account has to move to a paid plan. The plan's terms also
  ask not to process sensitive data. The questions are about public data, and the log keeps
  only the first 200 characters of each question.

**Teardown:**
- `sam delete` removes the `anp-agent` stack: the function, the API, the key, the usage plan,
  the role and the log group.
- Deleting `anp-agent-ecr` removes the repository and its images.
- The SSM parameter and the Anthropic workspace and key stay until removed by hand.
