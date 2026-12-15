# Setting up the CD by hand

How the AWS and GitHub side of the CD (ADR 0005) was created on 2026-12-11–14: in the
consoles, one step at a time, each step checked with read-only calls before the next. Use it
to rebuild the setup, or to check that AWS still matches `infra/iam/`.

**Rules:**
- One step at a time. Check it, on the screen and with the CLI, before the next one.
- No AWS Organizations or IAM Identity Center (the account is on the Free plan), and no
  long-lived key anywhere.
- **Before Add permissions, read the role's name in the page title.** On 2026-12-11 a
  policy went to the role that was open, not the one meant (ADR 0005).
- The JSON to paste is in `infra/iam/`. `render` below puts the real ids in place of the
  markers.
- In zsh, write `${VAR}` before a colon: `$VAR:r…` and `$VAR:l…` are modifiers there.

```bash
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
API_KEY_ID=$(aws cloudformation describe-stacks --region us-east-1 --stack-name anp-agent \
  --query "Stacks[0].Outputs[?OutputKey=='ApiKeyId'].OutputValue" --output text)
render() { sed -e "s/<ACCOUNT_ID>/${ACCOUNT}/g" -e "s/<API_KEY_ID>/${API_KEY_ID}/g" "$1"; }
# sim ROLE ACTION RESOURCE [CONTEXT_KEY=VALUE]: what the IAM Policy Simulator answers
sim() {
  local ctx=()
  if [ -n "${4:-}" ]; then
    ctx=(--context-entries "ContextKeyName=${4%%=*},ContextKeyValues=${4#*=},ContextKeyType=string")
  fi
  aws iam simulate-principal-policy --policy-source-arn "arn:aws:iam::${ACCOUNT}:role/${1}" \
    --action-names "$2" --resource-arns "$3" "${ctx[@]}" \
    --query 'EvaluationResults[0].EvalDecision' --output text
}
```

**The IAM Policy Simulator** answers the same in the console: <https://policysim.aws.amazon.com>
→ **Roles** → the role → **Select service** → the action → expand it, fill **Resource** and,
if any, the context key under **Simulation settings** → **Run simulation**. "allowed",
"denied" (implicit, no statement allows it) and "denied, explicitly" match the CLI's
`allowed`, `implicitDeny` and `explicitDeny`.

Its limits, met along the way:
- `cloudformation:CreateChangeSet` on the SAM transform
  (`arn:aws:cloudformation:us-east-1:aws:transform/Serverless-2016-10-31`) is always
  `implicitDeny`: the simulator does not evaluate ARNs of account `aws`. The console does
  not either: its policy summary leaves CloudFormation out for that statement and warns
  "some actions, resources, or conditions do not provide permissions". Both are expected.
  Only a real change set proves the statement: for the exec roles, the validation change
  set at the end did, on 2026-12-14; for `cd-plan`, the first `plan` does.
- An action with no resource type (`ecr:GetAuthorizationToken`, `logs:DescribeLogGroups`) is
  allowed only by `"Resource": "*"`; simulate it on `*`.
- `logs:*` and specific actions cannot go in the same call (`InvalidInput`).
- IAM may return a policy's keys in another order: compare with `jq -S`.

## Step 0: the OIDC subject (2026-12-11)

A throwaway workflow on a branch, `on: push` to that branch only, with no Environment and no
AWS, printed its token's claims (never the token). The subject:
`repo:lorenamelos@120689570/anp-agent@1470993510:ref:refs/heads/probe/oidc-sub`. That is the
immutable format, with the numeric ids of the owner and the repository
(`gh api repos/lorenamelos/anp-agent/actions/oidc/customization/sub` shows
`use_immutable_subject: true`). The branch and the run were deleted afterwards.

A probe cannot show the `:environment:` subject: a branch job cannot enter an Environment
that accepts `main` only, and naming an Environment that does not exist creates it without
protection. The first run of the CD proves it.

## Step 1: the OIDC provider

IAM → **Identity providers** → **Add provider** → **OpenID Connect**.
- Provider URL: `https://token.actions.githubusercontent.com`
- Audience: `sts.amazonaws.com`
- No thumbprint to enter: for GitHub, IAM trusts its own library of root CAs. A value the
  console fills in is not used. Do not click "Assign role".

| Check | On the screen | With the CLI |
|---|---|---|
| One provider | Banner "token.actions.githubusercontent.com added"; type OpenID Connect | `aws iam list-open-id-connect-providers` lists one ARN, `…:oidc-provider/token.actions.githubusercontent.com` |
| Audience | Audiences: `sts.amazonaws.com` | `aws iam get-open-id-connect-provider --open-id-connect-provider-arn "arn:aws:iam::${ACCOUNT}:oidc-provider/token.actions.githubusercontent.com"`: `Url` `token.actions.githubusercontent.com`, `ClientIDList` `["sts.amazonaws.com"]` |

## Step 2: `anp-agent-cfn-exec`

The role CloudFormation assumes to run the CD's change sets.

1. IAM → **Roles** → **Create role** → **Custom trust policy**: paste
   `render infra/iam/trust-cfn-exec.json`. **Next**.
2. **Add permissions:** nothing; no permissions boundary. **Next**.
3. Name `anp-agent-cfn-exec`; description `CloudFormation service role for CD deploys of
   stack anp-agent: updates the function's image and environment only.` No tags. **Create
   role**.
4. Open the role. **Its name is in the page title.** **Add permissions** → **Create inline
   policy** → **JSON**: paste `render infra/iam/policy-cfn-exec.json`. Name
   `anp-agent-cfn-exec`. **Create policy**. The summary leaves CloudFormation out and warns
   "some actions, resources, or conditions do not provide permissions": that is the
   statement `UseTheSamTransform`, whose ARN belongs to account `aws` (see the simulator's
   limits above).

| Check | On the screen | With the CLI |
|---|---|---|
| Trust | Trust relationships: `cloudformation.amazonaws.com`, condition `aws:SourceAccount` | `aws iam get-role --role-name anp-agent-cfn-exec`: that `AssumeRolePolicyDocument`, `MaxSessionDuration` 3600 |
| One inline policy | Permissions: `anp-agent-cfn-exec`, type "Customer inline" | `aws iam list-role-policies --role-name anp-agent-cfn-exec`: `["anp-agent-cfn-exec"]` |
| Its content | The JSON pasted | `aws iam get-role-policy --role-name anp-agent-cfn-exec --policy-name anp-agent-cfn-exec` equals the file (see "AWS still matches the repository") |
| Nothing attached | No AWS managed policy | `aws iam list-attached-role-policies --role-name anp-agent-cfn-exec`: `[]` |
| The function's role untouched | `anp-agent-AskFunctionRole-…`: `AskFunctionRolePolicy0` and `AWSLambdaBasicExecutionRole` only | `list-role-policies` and `list-attached-role-policies` on it |

**Simulator** (role `anp-agent-cfn-exec`; `FN=arn:aws:lambda:us-east-1:${ACCOUNT}:function:anp-agent-ask`,
`FNROLE=arn:aws:iam::${ACCOUNT}:role/anp-agent-AskFunctionRole-<suffix>`):

| Action | Resource | Context | Expected |
|---|---|---|---|
| `lambda:GetFunction`, `GetFunctionRecursionConfig`, `UpdateFunctionConfiguration`, `UpdateFunctionCode` | `${FN}` | | allowed |
| `iam:GetRole`, `GetRolePolicy`, `ListRolePolicies`, `ListAttachedRolePolicies` | `${FNROLE}` | | allowed |
| `ecr:BatchGetImage`, `GetDownloadUrlForLayer` | `repository/anp-agent` | | allowed |
| `iam:PassRole` | `${FNROLE}` | `iam:PassedToService=lambda.amazonaws.com` | allowed |
| `iam:PassRole` | `${FNROLE}` | `iam:PassedToService=ec2.amazonaws.com` | implicitDeny |
| `iam:PassRole` | `role/anp-agent-cfn-exec`, another role | `…=lambda.amazonaws.com` | implicitDeny |
| `apigateway:DELETE`, `PUT`, `PATCH`, `POST` | the API, the key, the usage plan | | implicitDeny |
| `iam:PutRolePolicy`, `DeleteRolePolicy`, `AttachRolePolicy`, `CreateRole`, `DeleteRole`, `UpdateAssumeRolePolicy` | `${FNROLE}`, `role/anp-agent-cfn-exec` | | implicitDeny |
| `logs:*` | `*` | | implicitDeny |
| `lambda:CreateFunction`, `DeleteFunction`, `AddPermission` | `${FN}` | | implicitDeny |
| `lambda:UpdateFunctionCode` | another function | | implicitDeny |

For example: `sim anp-agent-cfn-exec iam:PassRole "${FNROLE}" iam:PassedToService=lambda.amazonaws.com`.

## Step 3: `anp-agent-cd-plan`

The role of the `plan` job: pushes the image, creates and reads change sets, never executes
one.

1. **Create role** → **Custom trust policy** (not "Web identity": its wizard writes
   `StringLike` with a wildcard, and the subject must be exact): paste
   `render infra/iam/trust-cd-plan.json`. **Next**.
2. Nothing in **Add permissions**. **Next**.
3. Name `anp-agent-cd-plan`; description `GitHub Actions, environment production-plan:
   pushes the image and creates change sets for stack anp-agent; never executes them.`
   **Create role**.
4. Open it, **read the title**, **Create inline policy** → **JSON**:
   `render infra/iam/policy-cd-plan.json`. Name `anp-agent-cd-plan`.

| Check | On the screen | With the CLI |
|---|---|---|
| Trust | Federated `…:oidc-provider/token.actions.githubusercontent.com`; `StringEquals` on `aud` and on `sub` ending in `:environment:production-plan` | `aws iam get-role --role-name anp-agent-cd-plan`: that document, `MaxSessionDuration` 3600 |
| Policy | One inline policy, `anp-agent-cd-plan` | `list-role-policies`, `get-role-policy` (equals the file), `list-attached-role-policies` `[]` |

**Simulator** (role `anp-agent-cd-plan`; `STACK=arn:aws:cloudformation:us-east-1:${ACCOUNT}:stack/anp-agent/x`):

| Action | Resource | Context | Expected |
|---|---|---|---|
| `ecr:GetAuthorizationToken` | `*` | | allowed |
| the 8 push and inspect actions of `PushAndInspectTheImage` | `repository/anp-agent` | | allowed |
| `cloudformation:CreateChangeSet` | `${STACK}` | `cloudformation:RoleArn=arn:aws:iam::${ACCOUNT}:role/anp-agent-cfn-exec` | allowed |
| `cloudformation:CreateChangeSet` | `${STACK}` | none | implicitDeny |
| `cloudformation:CreateChangeSet` | `${STACK}` | `cloudformation:RoleArn=…/anp-agent-cfn-exec-manual` | implicitDeny |
| `cloudformation:DescribeChangeSet`, `DeleteChangeSet`, `ListChangeSets`, `DescribeStacks` | `${STACK}` | | allowed |
| `cloudformation:ExecuteChangeSet`, `UpdateStack`, `DeleteStack` | `${STACK}` | | **explicitDeny** |
| `iam:PassRole` | `role/anp-agent-cfn-exec` | `iam:PassedToService=cloudformation.amazonaws.com` | allowed |
| `iam:PassRole` | `role/anp-agent-cfn-exec` | `…=lambda.amazonaws.com` | implicitDeny |
| `iam:PassRole` | `role/anp-agent-cfn-exec-manual` | `…=cloudformation.amazonaws.com`, and none | implicitDeny |
| `lambda:GetFunction` | the function | | allowed |
| `lambda:UpdateFunctionCode` | the function | | implicitDeny |
| `cloudformation:CreateChangeSet` | the SAM transform | | implicitDeny (simulator limit; the first `plan` proves it) |

## Step 4: `anp-agent-cd-deploy`

The role of the `deploy` job, after the approval: executes the planned change set, reads the
function, the API key and the function's log. It creates nothing and passes no role.

As step 3, with `trust-cd-deploy.json` (`:environment:production`), `policy-cd-deploy.json`,
name `anp-agent-cd-deploy` and description `GitHub Actions, environment production: executes
the change set planned for stack anp-agent and checks the deploy; creates nothing.`

| Check | On the screen | With the CLI |
|---|---|---|
| Trust | `sub` ending in `:environment:production` | `aws iam get-role --role-name anp-agent-cd-deploy` |
| Policy | One inline policy, `anp-agent-cd-deploy` | `list-role-policies`, `get-role-policy` (equals the file), `list-attached-role-policies` `[]` |

**Simulator** (role `anp-agent-cd-deploy`):

| Action | Resource | Context | Expected |
|---|---|---|---|
| `cloudformation:ExecuteChangeSet`, `DescribeChangeSet`, `DescribeStacks`, `DescribeStackEvents` | `${STACK}` | | allowed |
| `cloudformation:CreateChangeSet`, `DeleteChangeSet`, `UpdateStack`, `DeleteStack` | `${STACK}` | | implicitDeny |
| `iam:PassRole` | `role/anp-agent-cfn-exec`, `role/anp-agent-cfn-exec-manual` | `…=cloudformation.amazonaws.com` | implicitDeny |
| `lambda:GetFunction` | the function | | allowed |
| `lambda:UpdateFunctionCode`; `ecr:PutImage` | the function; the repository | | implicitDeny |
| `apigateway:GET` | `arn:aws:apigateway:us-east-1::/apikeys/${API_KEY_ID}` | | allowed |
| `apigateway:GET` | `/apikeys`, another key | | implicitDeny |
| `apigateway:DELETE`, `PATCH` | the key | | implicitDeny |
| `logs:FilterLogEvents` | `log-group:/aws/lambda/anp-agent-ask` and `…:*` | | allowed |
| `logs:FilterLogEvents` | another log group | | implicitDeny |

## Step 5: the Environments, on GitHub

**Settings → Environments → New environment.** Names are case-sensitive and must match the
subjects above.

| | `production-plan` | `production` |
|---|---|---|
| Required reviewers | off | on: `lorenamelos`; **Prevent self-review off** (the maintainer merges and approves) |
| Wait timer | off | off |
| Allow administrators to bypass | **off** | **off** |
| Deployment branches and tags | Selected: one **Branch** rule, `main` (no wildcard) | the same |
| Secrets | none | none |
| Variables | `AWS_ROLE_ARN` = ARN of `anp-agent-cd-plan`; `ECR_REPOSITORY` = the repository URI; `CFN_EXEC_ROLE_ARN` = ARN of `anp-agent-cfn-exec` | `AWS_ROLE_ARN` = ARN of `anp-agent-cd-deploy` |

The ARNs and the URI are variables, not secrets: they are not credentials. The credentials
come from OIDC on every run.

| Check | On the screen | With the CLI (`R=repos/lorenamelos/anp-agent`) |
|---|---|---|
| Protection | The rules above | `gh api ${R}/environments/production-plan` and `…/production`: `can_admins_bypass: false`; `deployment_branch_policy` `{"protected_branches": false, "custom_branch_policies": true}`; for `production`, `required_reviewers` with `lorenamelos` and `prevent_self_review: false` |
| Branch rule | "main" under Deployment branches | `gh api ${R}/environments/<name>/deployment-branch-policies`: one policy, `name` `main`, `type` `branch` |
| Variables | The table above | `gh api ${R}/environments/<name>/variables` |
| Nothing at repository level | Settings → Secrets and variables → Actions: empty | `gh api ${R}/actions/variables` and `gh api ${R}/actions/secrets`: `total_count` 0 |

**The Environments must exist, protected, before any workflow that names them reaches
`main`:** a job that names an Environment that does not exist creates it, unprotected.

## Step 6: ECR keeps 10 images

The `anp-agent-ecr` stack has no role, and the CD never changes it. A change set, read
before it runs:

```bash
aws cloudformation create-change-set --region us-east-1 --stack-name anp-agent-ecr \
  --change-set-name ecr-keep-10-images --template-body file://infra/ecr.yaml \
  --description "Lifecycle: keep the 10 newest images (was 3)"
aws cloudformation wait change-set-create-complete --region us-east-1 \
  --stack-name anp-agent-ecr --change-set-name ecr-keep-10-images
aws cloudformation describe-change-set --region us-east-1 --stack-name anp-agent-ecr \
  --change-set-name ecr-keep-10-images --include-property-values
```

Expected: one change, Modify `Repository`, `Replacement` False, only
`/Properties/LifecyclePolicy/LifecyclePolicyText`. Anything else: `delete-change-set`. Then
`execute-change-set` and `wait stack-update-complete`.

**What this change set did not show (2026-12-14).** The repository had a policy that the
template did not declare: Lambda wrote it when the function was created, so that the Lambda
service can read the image. The update deleted it, and the change set listed only the
lifecycle. The function, idle, then went `Inactive` with `ImageAccessDenied`, and the API
answered 500 until 2026-12-15 (ADR 0005, the incident of 2026-12-14–15). The template now
declares the policy (`RepositoryPolicyText`). The rule since then: **after any change of
infrastructure, read what the template does not declare, and ask the real question**
(`infra/ask-check.sh`).

**Reading a change set, and after executing it.** A change set shows the differences of the
template, not every call its execution makes: on 2026-12-14 the execution deleted a policy
the change set did not list; on 2026-12-15 it wrote the scanning configuration and the
lifecycle again, while the change set listed only the policy. So, after `execute-change-set`
and `wait stack-update-complete`:
1. Read in CloudTrail the writes on the resource. CloudTrail takes 5 to 15 minutes to record
   them; read again if the list is empty. For the repository:

   ```bash
   aws cloudtrail lookup-events --region us-east-1 --start-time <the execution's start> \
     --lookup-attributes AttributeKey=EventSource,AttributeValue=ecr.amazonaws.com \
     --query 'Events[].CloudTrailEvent' --output json \
     | jq -r '.[] | fromjson | select(.readOnly == false)
              | [.eventTime, .eventName, .sourceIPAddress, (.errorCode // "ok")] | @tsv'
   ```

   Expected: only writes of properties the template declares (CloudFormation may write
   again some the change set did not list), made by `cloudformation.amazonaws.com`; no
   `Delete*` the change set did not list.
2. Ask the real question: `infra/warm.sh`, then `EXPECTED_COMMIT=<live commit>
   infra/ask-check.sh` (about US$ 0.0007).

| Check | On the screen | With the CLI |
|---|---|---|
| The stack | CloudFormation: `UPDATE_COMPLETE`, events only for `Repository` and the stack | `aws cloudformation describe-stacks --stack-name anp-agent-ecr`; `describe-stack-events` |
| The rule | ECR → `anp-agent` → Lifecycle policy: rule 2, "Keep the 10 newest images" | `aws ecr get-lifecycle-policy --repository-name anp-agent`: `countNumber` 10 |
| The template is the file | | `aws cloudformation get-template --stack-name anp-agent-ecr --query TemplateBody --output json \| jq -j . \| diff - infra/ecr.yaml` prints nothing (`jq -j`: `--output text` adds a newline) |
| The images | The same images as before | `aws ecr describe-images --repository-name anp-agent` |
| The repository policy | ECR → `anp-agent` → Permissions: `LambdaECRImageRetrievalPolicy` | `aws ecr get-repository-policy --repository-name anp-agent`: that statement, `lambda.amazonaws.com`, `aws:sourceArn` `…:function:*` |
| The function still reads its image | | `aws lambda get-function --function-name anp-agent-ask --query Configuration.State`: `Active`; then `infra/warm.sh` and `EXPECTED_COMMIT=<live commit> infra/ask-check.sh` |

## Step 7: `anp-agent-cfn-exec-manual`

The role of plan B: a manual `sam deploy --role-arn …/anp-agent-cfn-exec-manual` for the
structural changes the CD rejects. Only the administrator can pass it.

As step 2, with `trust-cfn-exec-manual.json`, `policy-cfn-exec-manual.json`, name
`anp-agent-cfn-exec-manual` and description `CloudFormation service role for manual deploys
of stack anp-agent (plan B): structural changes the CD rejects. Passed only by an
administrator with --role-arn.`

| Check | On the screen | With the CLI |
|---|---|---|
| Trust | As `anp-agent-cfn-exec` | `aws iam get-role --role-name anp-agent-cfn-exec-manual` |
| Policy | One inline policy, `anp-agent-cfn-exec-manual` | `list-role-policies`, `get-role-policy` (equals the file), `list-attached-role-policies` `[]` |
| The other four roles unchanged | | the same reads on `cd-plan`, `cd-deploy`, `cfn-exec` and the function's role |

**Simulator:**

| Role | Action | Resource | Context | Expected |
|---|---|---|---|---|
| `anp-agent-cd-plan`, `anp-agent-cd-deploy` | `iam:PassRole` | `role/anp-agent-cfn-exec-manual` | `…=cloudformation.amazonaws.com`, and none | **implicitDeny** (the most important one) |
| manual | `lambda:*` actions | the function, and `…:live` | | allowed |
| manual | `lambda:UpdateFunctionCode`, `DeleteFunction`, `CreateFunction` | another function | | implicitDeny |
| manual | `apigateway:POST`, `GET`, `PATCH`, `DELETE` | `/restapis`, `/restapis/*`, `/usageplans/*`, `/apikeys/*` in us-east-1 | | allowed |
| manual | `apigateway:POST`, `DELETE` | the same in another region | | implicitDeny |
| manual | the 14 IAM actions of `ManageTheFunctionRole` | `role/anp-agent-AskFunctionRole-<suffix>`, and a new suffix | | allowed |
| manual | `iam:PassRole` | the function's role | `…=lambda.amazonaws.com` | allowed |
| manual | `iam:PassRole` | the function's role | `…=ec2.amazonaws.com` | implicitDeny |
| manual | the 14 IAM actions, `UpdateAssumeRolePolicy`, `PassRole` | `cd-plan`, `cd-deploy`, `cfn-exec`, `cfn-exec-manual`, another role | | implicitDeny |
| manual | `iam:UpdateAssumeRolePolicy` | the function's role | | implicitDeny |
| manual | `iam:CreatePolicy` | any | | implicitDeny |
| manual | `logs:CreateLogGroup`, `DeleteLogGroup`, `PutRetentionPolicy`, `TagResource`, `FilterLogEvents` | the function's log group, and `…:*` | | allowed |
| manual | `logs:DescribeLogGroups` | `*` | | allowed |
| manual | `logs:FilterLogEvents`, `GetLogEvents`, `DeleteLogGroup` | another log group | | implicitDeny |
| manual | `ecr:BatchGetImage`, `GetDownloadUrlForLayer` | the repository | | allowed |
| manual | `ecr:PutImage`, `BatchDeleteImage`, `DeleteRepository` | the repository | | implicitDeny |

`apigateway:PUT` on the collections `/usageplans` and `/apikeys` comes back `implicitDeny`;
API Gateway has no PUT there (creating is a POST), so it changes nothing.

## AWS still matches the repository

Read-only. Prints nothing when every policy equals its file:

```bash
for r in cd-plan cd-deploy cfn-exec cfn-exec-manual; do
  aws iam get-role-policy --role-name "anp-agent-${r}" --policy-name "anp-agent-${r}" \
    --query PolicyDocument --output json | jq -S . | diff - <(render "infra/iam/policy-${r}.json" | jq -S .)
  aws iam get-role --role-name "anp-agent-${r}" --query Role.AssumeRolePolicyDocument \
    --output json | jq -S . | diff - <(render "infra/iam/trust-${r}.json" | jq -S .)
done
```

A change to a role is made in the console first, then here, in a PR.

## Before the first CD deploy: a change set with `cfn-exec`, never executed

It validates, without changing the function, the template with the `ImageUri` parameter,
the SAM transform run as `cfn-exec` (its statement `UseTheSamTransform`, which nothing else
can check), the role at creation time, and `infra/changeset_check.py` on a real change set.
The image is the one live now; only `AgentCommit` differs. Run from the repository, on the
branch of the CD:

```bash
LIVE=$(aws lambda get-function --region us-east-1 --function-name anp-agent-ask \
  --query Code.ResolvedImageUri --output text)
aws cloudformation create-change-set --region us-east-1 --stack-name anp-agent \
  --change-set-name cd-validation --change-set-type UPDATE \
  --template-body file://infra/template.yaml --capabilities CAPABILITY_IAM \
  --role-arn "arn:aws:iam::${ACCOUNT}:role/anp-agent-cfn-exec" \
  --parameters "ParameterKey=ImageUri,ParameterValue=${LIVE}" \
    ParameterKey=AgentCommit,ParameterValue=cdcheck \
  --tags Key=project,Value=anp-agent \
  --description "CD validation: the live image, AgentCommit only; never executed"
aws cloudformation wait change-set-create-complete --region us-east-1 \
  --stack-name anp-agent --change-set-name cd-validation
aws cloudformation describe-change-set --region us-east-1 --stack-name anp-agent \
  --change-set-name cd-validation --include-property-values > cd-validation.values.json
aws cloudformation describe-change-set --region us-east-1 --stack-name anp-agent \
  --change-set-name cd-validation > cd-validation.json
python3 infra/changeset_check.py cd-validation.values.json cd-validation.json \
  --image-uri "${LIVE}" --agent-commit cdcheck
aws cloudformation delete-change-set --region us-east-1 --stack-name anp-agent \
  --change-set-name cd-validation
```

Creating a change set does not tie the role to the stack; only executing one does.

**What it showed on 2026-12-14:**
- The first run failed on the statement nothing else can check: `cfn-exec` had no
  `cloudformation:CreateChangeSet` on the transform. The statement `UseTheSamTransform` went
  to both exec roles (ADR 0005).
- The second run came back `CREATE_COMPLETE` and `AVAILABLE`, and `changeset_check.py`
  allowed it. It is the fixture `tests/fixtures/changesets/cd-validation-2026-12-14.*`.
- Besides the image and the commit, the change set removes `sam build`'s
  `Metadata.SamResourceId` from `AskApi`, `AskFunction` and `AskLogGroup`, and changes
  `AskFunction`'s `DockerContext`. The check does not compare `Metadata`.
- **The risk it leaves for the first deploy:** whether executing a change of `Metadata`
  only calls the log group's or the API's service. `cfn-exec` has no permission on either.
  If one is needed, the execution fails, CloudFormation rolls back, and CloudTrail names the
  call:

  ```bash
  aws cloudtrail lookup-events --region us-east-1 --start-time <the run's start> \
    --lookup-attributes AttributeKey=Username,AttributeValue=AWSCloudFormation \
    --query 'Events[].CloudTrailEvent' --output json \
    | jq -r '.[] | fromjson | select(.errorCode) | [.eventSource, .eventName, .errorCode] | @tsv'
  ```
