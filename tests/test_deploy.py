"""The CD (docs/adr/0005-continuous-delivery.md), offline: the workflow follows the
repository's rules and its own (OIDC per Environment, minimal permissions, no expression in a
script), its path filter covers everything that goes into the image or the deploy, the IAM
policies in infra/iam/ keep their limits, and the fixtures carry no real account data."""

import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / ".github" / "workflows" / "deploy.yml"
IMAGE = ROOT / ".github" / "workflows" / "image.yml"
IMAGE_ACTION = ROOT / ".github" / "actions" / "image-check" / "action.yml"
IAM = ROOT / "infra" / "iam"
TEMPLATE = ROOT / "infra" / "template.yaml"
ECR_TEMPLATE = ROOT / "infra" / "ecr.yaml"
FIXTURES = ROOT / "tests" / "fixtures" / "changesets"

SUB_PREFIX = "repo:lorenamelos@120689570/anp-agent@1470993510"  # immutable subject (ADR 0005)
GITHUB_ROLES = {"cd-plan": "plan", "cd-deploy": "deploy"}  # role -> the job that assumes it
EXEC_ROLES = ("cfn-exec", "cfn-exec-manual")
FUNCTION_ROLE = "arn:aws:iam::<ACCOUNT_ID>:role/anp-agent-AskFunctionRole-*"
# In the image but not in the path filters: package metadata only (pyproject's readme and
# licence). The weekly image run covers them (ADR 0004).
NOT_FILTERED = {"README.md": "package metadata only", "LICENSE": "package metadata only"}


def deploy() -> dict:
    data = yaml.safe_load(DEPLOY.read_text())
    data["on"] = data.pop(True)  # YAML 1.1 reads `on` as true
    return data


def scripts(data: dict) -> list[str]:
    if "runs" in data:
        steps = data["runs"]["steps"]
    else:
        steps = [s for job in data["jobs"].values() for s in job["steps"]]
    return [s["run"] for s in steps if "run" in s]


# --- the workflow


def test_it_runs_only_on_main_or_by_hand():
    on = deploy()["on"]
    assert set(on) == {"push", "workflow_dispatch"}
    assert on["push"]["branches"] == ["main"]
    assert on["workflow_dispatch"]["inputs"]["digest"]["default"] == ""


def test_permissions_per_job_and_oidc_only_inside_an_environment():
    data = deploy()
    assert data["permissions"] == {}
    for name, job in data["jobs"].items():
        assert job["permissions"] == {"contents": "read", "id-token": "write"}, name
    assert data["jobs"]["plan"]["environment"] == "production-plan"
    assert data["jobs"]["deploy"]["environment"] == "production"
    assert data["jobs"]["deploy"]["needs"] == "plan"
    assert "secrets." not in DEPLOY.read_text()  # credentials come from OIDC only


def test_the_digest_input_is_checked_first_and_reaches_scripts_through_env():
    plan = deploy()["jobs"]["plan"]
    assert plan["env"]["ROLLBACK_DIGEST"] == "${{ inputs.digest }}"
    first = plan["steps"][0]["run"]
    assert '[[ "${ROLLBACK_DIGEST}" =~ ^sha256:[0-9a-f]{64}$ ]]' in first and "exit 1" in first
    for step in plan["steps"][1:]:
        assert "inputs.digest" not in step.get("run", "")


def test_aws_credentials_only_after_the_image_checks():
    uses = [s.get("uses", "") for s in deploy()["jobs"]["plan"]["steps"]]
    credentials = next(i for i, u in enumerate(uses)
                       if u.startswith("aws-actions/configure-aws-credentials@"))
    assert uses.index("./.github/actions/image-check") < credentials
    for name, job in deploy()["jobs"].items():
        for s in job["steps"]:
            if s.get("uses", "").startswith("aws-actions/configure-aws-credentials@"):
                assert s["with"]["role-session-name"] == f"{name}-${{{{ github.run_id }}}}"


# what fetches or runs code that is not the runner's or this repository's
DOWNLOADS = re.compile(r"\b(uvx?|pip3?|pipx|npx?|curl|wget|go install|docker (pull|run|buildx))\b")


def test_no_downloaded_code_runs_once_aws_credentials_are_there():
    # a compromised package or action could use the role (ADR 0005)
    for name, job in deploy()["jobs"].items():
        steps = job["steps"]
        credentials = next(i for i, s in enumerate(steps) if s.get("uses", "").startswith(
            "aws-actions/configure-aws-credentials@"))
        for s in steps[credentials + 1:]:
            assert "uses" not in s, f"{name}: an action after the credentials: {s['uses']}"
            assert not DOWNLOADS.search(s.get("run", "")), f"{name}: {s.get('name')}"
    plan = deploy()["jobs"]["plan"]["steps"]
    accepted = next(i for i, s in enumerate(plan) if "ecr_check.py accepted" in s.get("run", ""))
    assert "uv run" in plan[accepted]["run"]
    assert accepted < next(i for i, s in enumerate(plan)
                           if s.get("uses", "").startswith("aws-actions/configure-aws-credentials@"))


@pytest.mark.parametrize("script", ["changeset_check.py", "ecr_check.py"])
def test_the_checks_after_the_credentials_need_only_the_standard_library(script):
    import ast
    import sys

    tree = ast.parse((ROOT / "infra" / script).read_text())
    for node in tree.body:  # module level: runs whatever the subcommand
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module]
            for n in names:
                assert n.split(".")[0] in sys.stdlib_module_names, f"{script}: {n}"
    lazy = [n for n in ast.walk(tree) if isinstance(n, ast.Import) and n not in tree.body]
    assert all(a.name == "yaml" for n in lazy for a in n.names)  # only in `accepted`


@pytest.mark.parametrize("script", ["warm.sh", "ask-check.sh"])
def test_the_api_key_is_masked_before_any_use(script):
    lines = (ROOT / "infra" / script).read_text().splitlines()
    fetch = next(i for i, line in enumerate(lines)
                 if line.startswith("key=$(aws apigateway get-api-key"))
    uses = [i for i, line in enumerate(lines) if re.search(r"\$\{?key\b", line)]
    assert uses and uses[0] > fetch
    # the mask comes first; the only other use writes the header file; then the key is gone
    assert [lines[i] for i in uses] == [
        'if [ "${GITHUB_ACTIONS:-}" = true ]; then echo "::add-mask::${key}"; fi',
        lines[uses[1]]]
    assert lines[uses[1]].startswith("printf 'x-api-key: %s\\n' \"${key}\" > ")
    assert lines[uses[1] + 1] == "unset key"


def test_log_reads_join_the_pages_before_the_query():
    # with --output text the CLI applies --query to each page: an empty page adds "None"
    # (2026-12-15, the first real run of ask-check.sh)
    for path in [*(ROOT / "infra").glob("*.sh"), DEPLOY]:
        text = path.read_text()
        for call in re.finditer("filter-log-events", text):
            output = re.search(r"--output (\w+)", text[call.end():])
            assert output and output.group(1) == "json", f"{path.name}: {output}"


def test_the_image_check_gets_the_revision_label_of_the_pushed_image():
    plan = deploy()["jobs"]["plan"]["steps"]
    push = next(s for s in plan if s.get("id") == "push")
    check = next(s for s in plan if s.get("id") == "image")
    assert 'index .Config.Labels "org.opencontainers.image.revision"' in push["run"]
    assert check["env"]["REVISION"] == "${{ steps.push.outputs.revision }}"
    assert '--revision "${REVISION}"' in check["run"]


def test_deploy_runs_only_after_an_allowed_change_set():
    data = deploy()
    assert data["jobs"]["deploy"]["if"] == "needs.plan.outputs.verdict == 'allowed'"
    assert data["jobs"]["plan"]["outputs"]["verdict"] == "${{ steps.check.outputs.verdict }}"
    check = next(s for s in data["jobs"]["plan"]["steps"] if s.get("id") == "check")
    script = check["run"]
    # the verdict is written only on the branch where changeset_check.py passed
    assert script.index("infra/changeset_check.py") < script.index("verdict=allowed") \
        < script.index("exit 0") < script.index("delete-change-set")


def test_one_run_at_a_time_never_cancelled():
    assert deploy()["concurrency"] == {"group": "deploy-production",
                                       "cancel-in-progress": False}


@pytest.mark.parametrize("path", [DEPLOY, IMAGE_ACTION], ids=lambda p: p.name)
def test_no_expression_inside_a_script(path):
    # inputs and outputs reach scripts through env:, never spliced into the code
    data = deploy() if path == DEPLOY else yaml.safe_load(path.read_text())
    for script in scripts(data):
        assert "${{" not in script, script[:120]


def test_the_change_set_always_names_the_exec_role():
    text = DEPLOY.read_text()
    assert text.count("create-change-set") == 1
    assert '--role-arn "${CFN_EXEC_ROLE_ARN}"' in text
    assert "execute-change-set" in text and "--role-arn" not in text.split("deploy:\n")[1]


def test_scripts_use_braces_before_a_colon():
    # zsh reads $VAR:x as a modifier; ${VAR} works in both shells (docs/cd-setup.md)
    texts = [DEPLOY.read_text(), IMAGE_ACTION.read_text(),
             *(p.read_text() for p in (ROOT / "infra").glob("*.sh"))]
    for text in texts:
        assert not re.search(r"\$[A-Za-z_][A-Za-z0-9_]*:", text), \
            re.search(r".*\$[A-Za-z_][A-Za-z0-9_]*:.*", text).group(0)


# --- what triggers it


def glob_matches(pattern: str, path: str) -> bool:
    """GitHub's path filter: `**` crosses directories, `*` does not."""
    out = ""
    for token in re.split(r"(\*\*|\*)", pattern):
        out += {"**": ".*", "*": "[^/]*"}.get(token, re.escape(token))
    return re.fullmatch(out, path) is not None


def deploy_triggers(path: str) -> bool:
    return any(glob_matches(p, path) for p in deploy()["on"]["push"]["paths"])


def image_triggers(path: str) -> bool:
    pattern = re.search(r"grep -E '(\^\(.*?\))'", IMAGE.read_text()).group(1)
    return re.search(pattern, path) is not None


def copied_sources() -> list[str]:
    """Every source of a COPY from the build context (not --from another stage)."""
    sources = []
    for line in (ROOT / "Dockerfile").read_text().splitlines():
        if not line.startswith("COPY ") or "--from=" in line:
            continue
        sources += [t for t in line.split()[1:-1] if not t.startswith("--")]
    return sources


def changed_paths(source: str) -> list[str]:
    """Paths a diff shows when the source changes: the file, a file below a directory, and
    the gitlink of a submodule."""
    submodules = re.findall(r"path = (\S+)", (ROOT / ".gitmodules").read_text())
    path = ROOT / source
    if path.is_dir():
        return [f"{source}/x"] + ([source] if source in submodules else [])
    return [source]


def test_the_dockerfile_copies_what_was_expected():
    assert set(copied_sources()) >= {"pyproject.toml", "uv.lock", "src", "vendor/anp-mcp",
                                     *NOT_FILTERED}


@pytest.mark.parametrize("triggers", [deploy_triggers, image_triggers],
                         ids=["deploy.yml", "image.yml"])
def test_every_copy_source_is_in_the_path_filters(triggers):
    missing = [p for s in copied_sources() if s not in NOT_FILTERED
               for p in changed_paths(s) if not triggers(p)]
    assert not missing
    for exception in NOT_FILTERED:
        assert not triggers(exception), f"{exception} is filtered: drop the exception"


def test_every_file_the_deploy_runs_triggers_it():
    text = DEPLOY.read_text() + IMAGE_ACTION.read_text()
    used = set(re.findall(r"infra/[\w.-]+\.(?:sh|py|yaml)", text)) | {
        ".github/actions/image-check/action.yml", ".github/workflows/deploy.yml",
        "Dockerfile", ".dockerignore", ".trivyignore.yaml"}
    assert not [p for p in used if not deploy_triggers(p)]
    assert not deploy_triggers("README.md") and not deploy_triggers("docs/adr/0005.md")


# --- the IAM policies, as they are in AWS (docs/cd-setup.md)


def iam(kind: str, role: str) -> dict:
    return json.loads((IAM / f"{kind}-{role}.json").read_text())


def statements(doc: dict) -> list[dict]:
    return doc["Statement"]


def as_list(value) -> list:
    return value if isinstance(value, list) else [value]


ROLES = (*GITHUB_ROLES, *EXEC_ROLES)


def test_the_iam_files_are_the_four_roles_and_carry_no_real_ids():
    assert sorted(p.name for p in IAM.iterdir()) == sorted(
        f"{k}-{r}.json" for k in ("policy", "trust") for r in ROLES)
    for path in IAM.iterdir():
        text = path.read_text()
        assert not re.search(r"\d{12}", text), path.name
        assert set(re.findall(r"<[A-Z_]+>", text)) <= {"<ACCOUNT_ID>", "<API_ID>",
                                                        "<API_KEY_ID>"}, path.name


@pytest.mark.parametrize("role", GITHUB_ROLES)
def test_github_roles_trust_one_environment_exactly(role):
    (s,) = statements(iam("trust", role))
    assert s["Action"] == "sts:AssumeRoleWithWebIdentity"
    assert s["Principal"]["Federated"].endswith(":oidc-provider/token.actions.githubusercontent.com")
    environment = deploy()["jobs"][GITHUB_ROLES[role]]["environment"]
    assert s["Condition"] == {"StringEquals": {
        "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
        "token.actions.githubusercontent.com:sub": f"{SUB_PREFIX}:environment:{environment}"}}


@pytest.mark.parametrize("role", EXEC_ROLES)
def test_exec_roles_trust_cloudformation_of_this_account(role):
    (s,) = statements(iam("trust", role))
    assert s["Principal"] == {"Service": "cloudformation.amazonaws.com"}
    assert s["Condition"] == {"StringEquals": {"aws:SourceAccount": "<ACCOUNT_ID>"}}


@pytest.mark.parametrize("role", ROLES)
def test_resource_star_only_where_aws_allows_nothing_else(role):
    # GetAuthorizationToken and DescribeLogGroups have no resource type; a Deny may be wide
    for s in statements(iam("policy", role)):
        if "*" in as_list(s["Resource"]) and s["Effect"] == "Allow":
            assert as_list(s["Action"]) in (["ecr:GetAuthorizationToken"],
                                            ["logs:DescribeLogGroups"]), s["Sid"]


def passes(role: str) -> list[tuple[str, str]]:
    """(resource, service) of every iam:PassRole the role is allowed."""
    out = []
    for s in statements(iam("policy", role)):
        if s["Effect"] == "Allow" and "iam:PassRole" in as_list(s["Action"]):
            service = s["Condition"]["StringEquals"]["iam:PassedToService"]
            out += [(r, service) for r in as_list(s["Resource"])]
    return out


def test_who_can_pass_which_role():
    assert passes("cd-plan") == [("arn:aws:iam::<ACCOUNT_ID>:role/anp-agent-cfn-exec",
                                  "cloudformation.amazonaws.com")]
    assert passes("cd-deploy") == []
    for role in EXEC_ROLES:
        assert passes(role) == [(FUNCTION_ROLE, "lambda.amazonaws.com")]
    # the manual role is passed by an administrator only, never by a role of the CD
    assert not any("cfn-exec-manual" in r for role in ROLES for r, _ in passes(role))


def test_the_plan_role_never_changes_the_stack():
    allowed = [s for s in statements(iam("policy", "cd-plan")) if s["Effect"] == "Allow"]
    deny = [s for s in statements(iam("policy", "cd-plan")) if s["Effect"] == "Deny"]
    assert len(deny) == 1 and deny[0]["Resource"] == "*"
    assert set(deny[0]["Action"]) == {"cloudformation:ExecuteChangeSet",
                                      "cloudformation:UpdateStack", "cloudformation:DeleteStack"}
    for s in allowed:
        if "cloudformation:CreateChangeSet" in as_list(s["Action"]) and \
                ":stack/" in str(s["Resource"]):
            assert s["Condition"] == {"StringEquals": {
                "cloudformation:RoleArn": "arn:aws:iam::<ACCOUNT_ID>:role/anp-agent-cfn-exec"}}


def test_the_deploy_role_creates_nothing():
    actions = {a for s in statements(iam("policy", "cd-deploy")) for a in as_list(s["Action"])}
    assert actions == {"cloudformation:ExecuteChangeSet", "cloudformation:DescribeChangeSet",
                       "cloudformation:DescribeStacks", "cloudformation:DescribeStackEvents",
                       "lambda:GetFunction", "apigateway:GET", "logs:FilterLogEvents"}


@pytest.mark.parametrize("role", EXEC_ROLES)
def test_exec_roles_touch_iam_only_on_the_function_role(role):
    for s in statements(iam("policy", role)):
        if any(a.startswith("iam:") for a in as_list(s["Action"])):
            assert as_list(s["Resource"]) == [FUNCTION_ROLE], s["Sid"]
            assert "iam:UpdateAssumeRolePolicy" not in as_list(s["Action"])


def test_the_cd_exec_role_has_no_write_outside_the_function():
    actions = {a for s in statements(iam("policy", "cfn-exec")) for a in as_list(s["Action"])}
    writes = {a for a in actions if not re.match(r"\w+:(Get|List|BatchGet)", a)}
    assert writes == {"lambda:UpdateFunctionConfiguration", "lambda:UpdateFunctionCode",
                      "iam:PassRole", "cloudformation:CreateChangeSet"}


SAM_TRANSFORM = "arn:aws:cloudformation:us-east-1:aws:transform/Serverless-2016-10-31"


@pytest.mark.parametrize("role", EXEC_ROLES)
def test_exec_roles_use_the_sam_transform_and_create_no_change_set(role):
    # with a role on the stack, CloudFormation expands the transform as that role (ADR 0005)
    for s in statements(iam("policy", role)):
        if any(a.startswith("cloudformation:") for a in as_list(s["Action"])):
            assert s == {"Sid": "UseTheSamTransform", "Effect": "Allow",
                         "Action": "cloudformation:CreateChangeSet", "Resource": SAM_TRANSFORM}


# --- the stack and the fixtures


class RefLoader(yaml.SafeLoader):
    """Reads !Ref as {"Ref": ...}; the other short tags as None."""


RefLoader.add_constructor("!Ref", lambda loader, node: {"Ref": loader.construct_scalar(node)})
RefLoader.add_multi_constructor("!", lambda loader, suffix, node: None)


def test_the_template_takes_the_image_by_digest():
    t = yaml.load(TEMPLATE.read_text(), Loader=RefLoader)
    param = t["Parameters"]["ImageUri"]
    assert param["Default"] == ""  # sam build && sam deploy write ImageUri themselves
    assert t["Resources"]["AskFunction"]["Properties"]["ImageUri"] == {"Ref": "ImageUri"}
    pattern = re.compile(param["AllowedPattern"])
    repo = "123456789012.dkr.ecr.us-east-1.amazonaws.com/anp-agent"
    assert pattern.fullmatch("") and pattern.fullmatch(f"{repo}@sha256:{'a' * 64}")
    assert not pattern.fullmatch(f"{repo}:git-{'a' * 40}-r1-a1")  # a tag can move; a digest not


def test_ecr_keeps_the_10_newest_images():
    text = ECR_TEMPLATE.read_text()
    policy = json.loads(yaml.load(text, Loader=RefLoader)["Resources"]["Repository"]["Properties"]
                        ["LifecyclePolicy"]["LifecyclePolicyText"])
    keep = next(r for r in policy["rules"] if r["selection"]["countType"] == "imageCountMoreThan")
    assert keep["selection"]["countNumber"] == 10
    assert "Keep the 10 newest images" in text and "Keeps the 10 newest images" in text


def test_ecr_lets_lambda_read_the_images():
    # undeclared, the policy was deleted by an update of the stack (ADR 0005, 2026-12-14)
    repository = yaml.load(ECR_TEMPLATE.read_text(), Loader=RefLoader)["Resources"]["Repository"]
    (statement,) = repository["Properties"]["RepositoryPolicyText"]["Statement"]
    assert statement["Sid"] == "LambdaECRImageRetrievalPolicy"
    assert statement["Principal"] == {"Service": "lambda.amazonaws.com"}
    assert {"ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"} <= set(statement["Action"])
    assert "aws:sourceArn" in statement["Condition"]["StringLike"]


def test_the_fixtures_carry_no_real_data():
    for path in FIXTURES.glob("*.json"):
        text = path.read_text()
        # account ids (not the fake uuids' last group)
        assert set(re.findall(r"(?<![\d-])\d{12}(?!\d)", text)) <= {"123456789012"}, path.name
        assert set(re.findall(r"/Users/[^/\"]+", text)) <= {"/Users/example"}, path.name
        assert set(re.findall(r"AskFunctionRole-(\w+)", text)) <= {"AbCdEfGhIjKl"}, path.name
        assert set(re.findall(r"\"PhysicalResourceId\": \"(\w{10})\"", text)) <= {
            "a1b2c3d4e5"}, path.name
