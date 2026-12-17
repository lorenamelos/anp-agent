# ADR 0005: continuous delivery with approval

Status: accepted, 2026-12-14.

## Context

Until now every deploy ran from the maintainer's machine (ADR 0003): `sam build`, a change
set read before it was executed, short-lived credentials (`aws login`).
- `main` and production drift apart. The handler of PR #12 is on `main` and not on Lambda.
- The change set was always read before it ran. That has to stay.
- No long-lived AWS key goes to GitHub: OIDC only.
- The OIDC provider and the roles are created by hand in the console, one step at a time
  (docs/cd-setup.md). The repository keeps them as documentation (`infra/iam/`).

## Decision

**After a merge to `main` that touches the image or the stack, `.github/workflows/deploy.yml`
builds and checks the image, creates a change set and shows it; the maintainer approves; the
workflow executes that change set and checks the result.** It is continuous delivery:
dropping the approval (continuous deployment) is left for later (see the alternatives).

### Two jobs, two Environments, four roles

| Role | Used by | Can |
|---|---|---|
| `anp-agent-cd-plan` | job `plan`, Environment `production-plan` (no reviewer, `main` only) | push to the `anp-agent` repository; create, read and delete change sets of stack `anp-agent`, only with `anp-agent-cfn-exec`; read the function. An explicit Deny of `ExecuteChangeSet`, `UpdateStack`, `DeleteStack` |
| `anp-agent-cd-deploy` | job `deploy`, Environment `production` (reviewer, `main` only) | execute and read change sets of the stack; read the function, the API key `<API_KEY_ID>`, the function's log. Creates nothing, passes no role |
| `anp-agent-cfn-exec` | CloudFormation, passed by `cd-plan` only | update the function's code and configuration; read and pass its role (to Lambda only); pull the image; use the SAM transform |
| `anp-agent-cfn-exec-manual` | CloudFormation, passed by the administrator only (plan B) | everything of this stack: the function, the API, the function's role, its log group; use the SAM transform |

- The policies, as they are in AWS, are in `infra/iam/`, with `<ACCOUNT_ID>`, `<API_ID>`
  and `<API_KEY_ID>` for the real values. How they were created and checked, screen by
  screen and with the CLI: `docs/cd-setup.md`. `tests/test_deploy.py` keeps their limits.
- The roles of GitHub only talk to CloudFormation, ECR and the reads of the checks. The
  resources change only through a change set, with a role no job can assume.
- `cfn-exec` has no `Create*` or `Delete*`, no API Gateway, no logs and no write to IAM.
  A change set that needs them fails the check below, and is deployed by hand.

### OIDC: the subject is the Environment

The trust policies require, with `StringEquals`, the audience `sts.amazonaws.com` and the
subject `repo:lorenamelos@120689570/anp-agent@1470993510:environment:<name>`.
- **The immutable format.** Since 2026 GitHub puts the owner's and the repository's numeric
  ids in the subject. A repository renamed, or deleted and created again with the same name,
  does not match. A probe workflow printed the subject of a branch job on 2026-12-11; the
  `:environment:` suffix is from GitHub's documentation and the first run proves it.
- **Environment, not branch.** A job gets a token with `environment:production` only when
  it declares that Environment. The Environment accepts `main` only, requires the
  maintainer's approval, and administrators cannot bypass it. With `ref:refs/heads/main` in
  the subject, any job on `main` without an Environment could assume the role, with no
  approval: a `workflow_dispatch`, or a new job in another workflow. The token of a job
  with an Environment does not carry the branch, so the Environment's branch rule is what
  keeps it on `main`.
- Sessions last 1 hour at most.

### Build once, deploy by digest

- `plan` runs `.github/actions/image-check`, the steps of CI's `image.yml`: the same build
  (the `Dockerfile`'s defaults, no build arguments, arm64), the offline smoke test, the Trivy
  scan and its gate. The deploy adds one label, below.
- It pushes that local image as `git-<sha>-r<run_id>-a<attempt>`: one tag per attempt, so a
  second run of the same commit, or "Re-run failed jobs", is neither blocked nor moves a
  tag. The repository is `MUTABLE`, so `plan` refuses to push a tag that already exists. A
  rollback reads the commit from the `git-<sha>-` prefix.
- **The build is reproducible: the same code gives the same digest.** This ADR first said
  the opposite, and the rule "exactly one `git-*` tag per digest" rested on it. On
  2026-12-17, Deploy #3 (run 49937069409, commit `3f3ccf2`) changed only the CD's files: it
  rebuilt, from the layer cache, the image of Deploy #2 (commit `057f394`,
  `sha256:639737a9…`), its push added a second `git-*` tag to that digest, and the check
  stopped the plan. Since then:
  - the deploy labels the image with its commit, `org.opencontainers.image.revision`, through
    the build's `labels` (an input of the action, not a build argument: the `Dockerfile`
    keeps none, as `sam build` passes none). The label changes the image's config, not its
    layers: two commits never share a digest, and the cache still serves the layers;
  - attempts of one commit can still share a digest, each under its own tag: the rule is
    one commit per digest.
- After the push (`infra/ecr_check.py image`):
  - the `git-*` tags of the digest name one commit, this one;
  - the image's revision label is that commit. It is read from the local image, whose config
    is the one in ECR (below), so it costs no AWS permission and no download. A rollback
    does not check it: reading the label from ECR needs the config blob
    (`GetDownloadUrlForLayer` and a download), and the tags already give the commit;
  - a single-platform manifest: Lambda takes a manifest, not an index, so the build has
    provenance and SBOM attestations off;
  - the manifest in ECR has, as its config, the id of the local image: ECR holds the image
    that was smoke-tested and scanned.
- The change set sets the template parameter `ImageUri` to `REPOSITORY@sha256:…`. `sam build
  && sam deploy` ignore it: they build the image and write the function's `ImageUri`
  themselves (checked with SAM CLI 1.174.1 on 2026-12-14).
- **The digest proves the image; `agent_commit`, in the request log, proves the
  configuration that runs it.** After the deploy, the job compares the live digest
  (`lambda get-function`) with the planned one, and asks one real question whose
  request-log line must carry the planned commit.

### ECR's scan fails on any HIGH: a deliberate departure from E27

E27 is the image rule of ADR 0004: fail on HIGH or CRITICAL findings **with a fix**. Trivy
applies it in `plan` as in CI. ECR's scan on push, the second opinion, fails on **any**
HIGH or CRITICAL finding, fixed or not (`infra/ecr_check.py scan`):
- ECR's basic scan does not report whether a fix exists, so the rule cannot be applied
  there. The safe reading is to fail.
- The two scanners run on the same image at the same time. A finding only one of them sees
  is something to look at before a deploy, not after.
- It has caught what CI could not: on 2026-12-10, ECR's scan on push found 5 HIGH findings
  published after the CI scan of the day before (ADR 0003).
- A HIGH without a fix that applies becomes an entry in `.trivyignore.yaml`, with a
  statement and an expiry (ADR 0004). The ECR check honours the entries that have not
  expired.

### The change set is checked before it is shown for approval

`plan` creates the change set with the template as committed, the role `cfn-exec`, and two
parameters, `ImageUri` and `AgentCommit`. The others take the template's defaults: a value
changed by hand would show up as a change. Then `infra/changeset_check.py` reads it, with and
without property values.

**The allowlist comes from the change sets of the real deploys:**
- `AskFunction`: Modify, `Replacement: False`, only `/Properties/Code/ImageUri` and
  `/Properties/Environment/Variables/ANP_AGENT_COMMIT`. Its other properties must be equal
  in `BeforeContext` and `AfterContext`, which catches a change of the function's `Role`.
- `AskApi`: Modify, `Replacement: False`, one property detail only: `Body`, Dynamic, caused
  by `AskFunction.Arn`, with its properties equal before and after. CloudFormation cannot
  know the ARN stays the same until it executes; on 2026-12-10 the execution made no API
  Gateway call.
- **`Metadata` is never compared.** `sam build` writes the absolute path of the build
  context there (`DockerContext`) and a `SamResourceId` on every resource; the CD sends the
  template as committed (`..`, no `SamResourceId`). Compared, it would fail the first CD
  deploy and every CD deploy after a manual one. So a resource whose only change is its
  `Metadata` (Modify, no replacement, equal properties) passes too: on 2026-12-14 the
  validation change set showed `AskLogGroup` that way.

**Anything else fails with `structural change: deploy manually`**: Remove, Add,
`Replacement` True or Conditional, another resource, another property. An empty change set
fails with `no changes`, a separate reason. A change set that fails is shown in the
summary, then deleted: there is nothing to approve. `deploy` reads the change set again,
runs the same check, and executes that ARN.

**The summary of `plan`:** the commit, the Trivy and ECR results, the image live before the
run, and the change set: each resource's action, type and `Replacement`, then each change
before → after (the image without its registry, which holds the account id).

### The stack keeps the last role

Once a change set runs with a role, CloudFormation uses that role for every later operation
on the stack that names none, and a stack cannot go back to no role. After the first CD
deploy, a `sam deploy` without `--role-arn` would run with `cfn-exec`, which cannot make the
structural changes the manual deploy is for.

**So every operation on stack `anp-agent` names its role:** the CD names `cfn-exec`; the
manual deploy names `cfn-exec-manual` (README, "Plan B"). `sam delete` has no `--role-arn`,
so the stack is deleted with `aws cloudformation delete-stack --role-arn …`.
- Neither `cd-plan` nor `cd-deploy` can pass `cfn-exec-manual` (IAM Policy Simulator,
  docs/cd-setup.md).
- `ExecuteChangeSet` should need no `iam:PassRole`: the role is passed when the change set
  is created. If the first run proves otherwise, `cd-deploy` gets `PassRole` on
  `anp-agent-cfn-exec` only.

**The SAM transform runs as that role too.** On 2026-12-14 the validation change set (the
live image, only `AgentCommit` changed, never executed; docs/cd-setup.md) failed: `cfn-exec`
was "not authorized to perform: cloudformation:CreateChangeSet on resource:
arn:aws:cloudformation:us-east-1:aws:transform/Serverless-2016-10-31". With a role,
CloudFormation expands the template with that role, not only with the caller's
credentials.
- Both exec roles got the statement `UseTheSamTransform`: `cloudformation:CreateChangeSet`
  on the transform's ARN only. It lets them use the transform; it creates no change set on
  any stack. `cd-plan` has the same statement.
- **Neither the console nor the IAM Policy Simulator can check it.** The ARN belongs to
  account `aws`: the console's policy summary does not list CloudFormation for it and warns
  "some actions, resources, or conditions do not provide permissions"; the simulator answers
  `implicitDeny` for any such ARN. Only a real change set proves the statement.
- **The validation change set of 2026-12-14 proved it.** Created again after the change, the
  same change set came back `CREATE_COMPLETE` and `AVAILABLE`, and `changeset_check.py`
  allowed it (the fixture `cd-validation-2026-12-14`). It was deleted without being
  executed.
- The first `plan` would have failed the same way, with nothing changed. The manual deploy
  too: `sam deploy --role-arn …/anp-agent-cfn-exec-manual` expands the same transform.

### No downloaded code runs with AWS credentials

In both jobs, once `configure-aws-credentials` has run, nothing runs but the runner's own
tools (the AWS CLI, Docker, Python) and this repository's code; `tests/test_deploy.py`
fails on an action, `uv`, `pip`, `curl` or `docker buildx` after that step.
- The only downloaded package, pyyaml, reads `.trivyignore.yaml` before the credentials;
  `infra/ecr_check.py accepted` writes the ids accepted that day to a JSON file, which the
  ECR scan check reads with the standard library.
- The manifest of the pushed image is read with `aws ecr batch-get-image`, not with buildx.
- A compromised package can still reach what the job builds, but not the role.

**The API key is masked before any use.** `infra/warm.sh` and `infra/ask-check.sh` write it
to a header file (mode 600), never to the command line; in GitHub Actions they first send
`::add-mask::`, so no log line can show it, even with `set -x` added later.

### After the deploy

`deploy` checks the live digest and commit, runs `infra/warm.sh` (since PR #12 its 400
proves the init), asks one real question with `infra/ask-check.sh` (about US$ 0.0007 on the
key `anp-agent-api`, part of every deploy), and puts the init time from the log in the
summary.

**No automatic rollback.** A failure fails the job, GitHub sends an email, and the summary
has the command to go back:

```bash
gh workflow run deploy.yml -f digest=sha256:…   # the image that was live before
```

- That run builds nothing: it reads the commit from the image's `git-*` tag (not from
  `main`), creates the change set, and goes through the same check and approval.
- Only images the CD pushed qualify. Those `sam deploy` pushed have no `git-*` tag; going
  back to one of them is plan B.
- A failed warm-up or question can be transient (Anthropic, a cold start). A blind rollback
  could undo a good deploy. A rollback of the stack does not apply either: the update
  completed.
- **ECR keeps 10 images** (3 until 2026-12-14). `plan` pushes before the approval, so a few
  rejected plans could have expired the live image and the one to go back to.

### The process, and the incident of 2026-12-11

The resources were created by hand, one step at a time, and each step was checked with
read-only CLI calls before the next (docs/cd-setup.md). That process caught a mistake:
- On 2026-12-11 the inline policy of `anp-agent-cfn-exec` was created on the wrong role,
  the function's own `anp-agent-AskFunctionRole-…`, from 16:53:26 to 16:56:58 UTC. That
  would have let code running in the function update the function and pass its role.
- The check of that step found it, and the policy was moved to the right role.
- No use: CloudTrail had no event by sessions of the function's role between 16:50 and
  17:10. The role's `RoleLastUsed` stayed at 2026-12-10 18:33:59, the last real question.
  The code and configuration of the function had not changed since 2026-12-10, and drift
  detection on the stack came back `IN_SYNC`.
- The setup now says to check the role's name in the page title before adding a policy.

### The incident of 2026-12-14–15: production down after an update of the ECR stack

- **2026-12-04 22:42:46 UTC.** When the function was created, Lambda wrote a policy on the
  ECR repository (`LambdaECRImageRetrievalPolicy`: the Lambda service may read the image;
  `SetRepositoryPolicy` invoked by `lambda.amazonaws.com`). `infra/ecr.yaml` never declared
  it.
- **2026-12-14 01:03:31 UTC.** The change set that took the lifecycle from 3 to 10 images
  (docs/cd-setup.md, step 6) updated the `Repository`, and CloudFormation deleted that
  policy (`DeleteRepositoryPolicy`, in the same second as `PutLifecyclePolicy`). The change
  set showed only `LifecyclePolicyText`. The check of the step read the lifecycle, the
  template and the images, not the repository policy.
- **Then.** The function, idle since 2026-12-10, went `Inactive` with `ImageAccessDenied`:
  Lambda could not read its image to bring it back. When is not known; the last image pull
  that worked was on 2026-12-13 at 18:32 UTC. From then on API Gateway answered 500 to every
  request, with no line in the function's log and no Anthropic call.
- **Found on 2026-12-15** by the first run of `infra/ask-check.sh`, against production,
  before the merge of the CD. The first CD deploy would have failed too: per AWS's
  documentation, Lambda puts the statement back only for a caller with
  `ecr:GetRepositoryPolicy` and `ecr:SetRepositoryPolicy`, and `cfn-exec` has neither.
- **Recovery, on 2026-12-15 (UTC); every write by the maintainer:**
  - 19:11:39 and 19:15:39: `SetRepositoryPolicy` with the exact policy of 2026-12-04, taken
    from CloudTrail (the second one repeated the first);
  - 19:15:57 and 19:30:13: two requests through the API. Neither brought the function back:
    with `ImageAccessDenied`, an invocation does not reactivate it;
  - 19:30:55: `update-function-code` with the same image URI the stack records (no drift).
    `Active` at 19:31:12;
  - `infra/warm.sh` (504 on the first cold start, then 400), and at 19:32:56 the real
    question: 200, `answered`, `agent_commit` `687af54`, US$ 0.0007.
- **Who did what.** CloudTrail shows the same identity (`lorena-admin`) for every call. The
  `sid` in the user agent separated the terminals: `2bfb78a7ef20` on the calls from the
  maintainer's own terminal (19:11:39, and `warm.sh` at 19:15:04), `c132aa38fcdd` on the
  calls run through Claude Code. It did not separate the maintainer from the assistant: the
  maintainer's commands and the assistant's reads in Claude Code both carry `c132aa38fcdd`.
  What the `sid` stands for is not asserted here. Which writes were the maintainer's was
  settled by the shell history of the other terminal and by the conversation; the
  assistant ran no write.
- **The lessons.**
  - **CloudFormation protects only what the template declares.** A service of AWS can write
    configuration on a resource the stack manages (here, Lambda wrote the repository
    policy), and the next update of that resource deletes it.
  - **A change set shows the differences of the template, not every call its execution
    makes.** On 2026-12-14 the execution deleted a policy the change set did not list; on
    2026-12-15 it wrote the scanning configuration and the lifecycle again, while the change
    set listed only the policy.
  - So, after any change of infrastructure: read in CloudTrail the writes on the resource,
    and ask the real question.
- **The fix:** `infra/ecr.yaml` declares the policy (`RepositoryPolicyText`, identical to
  the original), so that no update of the stack deletes it again. The check of step 6 now
  reads the repository policy and the function's state, and asks the real question
  (docs/cd-setup.md).
- **Applied on 2026-12-15** with the change set `ecr-repository-policy`, read before it ran:
  one change, Modify `Repository`, no replacement, only `RepositoryPolicyText` (Add), the
  same document as the policy on the repository. Executed at 22:14 UTC. CloudTrail shows
  three writes by CloudFormation, `SetRepositoryPolicy`, `PutImageScanningConfiguration`
  and `PutLifecyclePolicy` (every property the template declares, written again; the change
  set listed only the policy), and no deletion. Then: the repository policy, the lifecycle
  (10 images) and the stack's template equal `infra/ecr.yaml`; the function `Active`; the
  warm-up 400; the real question at 22:17 answered, `agent_commit` `687af54`, US$ 0.0007.

### Cost and time

- **Actions:** free (public repository, standard runners, ARM included).
- **AWS:** STS, CloudFormation and ECR's basic scan are free. 10 images of about 300 MB cost
  at most about US$ 0.30 a month.
- **Anthropic:** about US$ 0.0007 per deploy. A merge that touches neither the image nor the
  stack does not run the workflow.
- **Wall time, estimated before the first run:** `plan` 3–4 min, `deploy` about 3 min, plus
  the approval.

## Alternatives

| Decision | Chosen | Alternative, and when it becomes worth it |
|---|---|---|
| Roles | plan, deploy, exec, and a manual exec role | **One role for everything:** simpler, but a GitHub token could change Lambda, API Gateway, IAM and the logs directly, outside CloudFormation. Worth it only with many stacks and one maintainer who wants fewer parts. |
| Subject | The Environment | **The branch (`ref:refs/heads/main`):** any job on `main` could assume the role, with no approval. Worth it only where Environments are not available (private repositories on a free plan) and with a separate check on the job. |
| Change set | `aws cloudformation create-change-set`, checked by a script | **`sam deploy --no-execute-changeset` in CI:** it builds again inside the job and needs SAM CLI there. Worth it when the template needs packaging (S3 artifacts, nested stacks). |
| Approval | A required reviewer | **Continuous deployment:** no approval. Worth it after a run of deploys where the check never let a wrong change through, with the warm-up and the question trusted, and an automatic rollback. |
| Rollback | By hand, by digest | **Automatic, on a failed warm-up or question:** worth it when those failures are rare and never transient. **Lambda versions and an alias with gradual traffic (CodeDeploy):** worth it with real traffic. |
| ECR scan | Fails on any HIGH | **Only with a fix (E27):** with ECR enhanced scanning (Amazon Inspector), which reports fix availability. It is billed per image. |
| Proof of the image | The manifest's config is the checked image | **Signed images** (cosign, Notation) verified before the deploy: worth it with more than one person or pipeline pushing images. |
| Credentials | OIDC | **An access key in a GitHub secret:** never (rule of the project). |

## Consequences

- The first CD deploy is the merge of this PR. It also takes PR #12's handler to Lambda.
- Every structural change is a manual deploy with `cfn-exec-manual`.
- To be proved by the first run (if one fails, nothing changes: the role is not assumed, or
  CloudFormation rolls the update back):
  - the `:environment:` suffix of the subject;
  - `CreateChangeSet` on the SAM transform by `cd-plan` (the validation change set was
    created with the maintainer's credentials, so it proves only `cfn-exec`'s statement);
  - `cfn-exec`'s writes, and `ExecuteChangeSet` without `PassRole`;
  - **the changes of `Metadata` only.** The first CD change set also changes the `Metadata`
    of `AskLogGroup` (and of `AskApi` and `AskFunction`): `sam build`'s `SamResourceId` goes
    away. Whether CloudFormation calls the log group's or the API's service for that is not
    known. `cfn-exec` has no permission on either. If a call is needed, the execution fails
    for lack of permission, CloudFormation rolls the update back, the function stays on the
    image it had, and CloudTrail names the call (`errorCode` `AccessDenied`, `invokedBy`
    `cloudformation.amazonaws.com`): only that permission is added. It can happen once:
    afterwards the stack has no `SamResourceId`, until a manual deploy writes it again.
- "Re-run failed jobs" on a failed `plan` builds and pushes again, under a new tag and a new
  change set name (both carry the attempt). The build is reproducible, so the push often
  adds that tag to the digest of the failed attempt.
- A workflow change on `main` runs the deploy, as a code change does.

**Known limits:**
- **Plan B has never run.** Neither `sam deploy --role-arn …/anp-agent-cfn-exec-manual` nor
  `aws cloudformation delete-stack --role-arn …/anp-agent-cfn-exec-manual`: the role's
  permissions were checked with the IAM Policy Simulator only. Its `UseTheSamTransform` is
  the statement the validation change set proved, but for `cfn-exec`. The first structural
  change will be the first run; if a permission is missing, CloudFormation rolls back and
  CloudTrail names the call.

**Left out:**
- Image signing and SBOM attestations (see the alternatives).
- An alarm on errors after the deploy: the warm-up and the question are the checks.
- The `anp-agent-ecr` stack: the CD never changes it. It is changed by hand, with a change
  set read before it runs, as on 2026-12-14.
