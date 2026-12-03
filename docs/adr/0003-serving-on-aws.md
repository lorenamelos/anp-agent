# ADR 0003: serving on AWS

Status: accepted, 2026-12-03. Not yet deployed.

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
  - the question's own limit is 25 s (`ANP_AGENT_QUESTION_TIMEOUT_S`);
  - the Lambda timeout is 28 s.

  When the 25 s run out after some tool results came back, the answer is the deterministic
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
  - The anp-mcp subprocess gets no `AWS_*` variables.
- **Two stacks.**
  - `anp-agent-ecr` (`infra/ecr.yaml`): the image repository. It keeps the 3 newest images
    and empties itself on delete.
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
| Per question (R4) | 40,000 tokens, 10 LLM calls, 6 anp-mcp calls, 25 s |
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

The cold start on Lambda itself is measured after the deploy (stage 3, part C).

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
