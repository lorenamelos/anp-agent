"""The image checks in CI (docs/adr/0004-image-checks-in-ci.md), offline: the CI build and
`sam build` cannot drift apart, the workflow follows the repository's rules, exceptions to
the scan carry a reason and an expiry, and the scan summary marks what fails the gate."""

import datetime as dt
import re
from pathlib import Path

import pytest
import yaml

from infra import scan_summary

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "infra" / "template.yaml"
IMAGE_WORKFLOW = ROOT / ".github" / "workflows" / "image.yml"
DEPLOY_WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"
IMAGE_ACTION = ROOT / ".github" / "actions" / "image-check" / "action.yml"
# contents: read for the whole workflow, nothing per job; deploy.yml grants per job
# (tests/test_deploy.py)
READ_ONLY_WORKFLOWS = [IMAGE_WORKFLOW, ROOT / ".github" / "workflows" / "evals.yml",
                       ROOT / ".github" / "workflows" / "ci.yml"]
PINNED = [*READ_ONLY_WORKFLOWS, DEPLOY_WORKFLOW, IMAGE_ACTION]
TRIVYIGNORE = ROOT / ".trivyignore.yaml"
MAX_EXCEPTION_DAYS = 90


class CfnLoader(yaml.SafeLoader):
    """Reads CloudFormation's short tags (!Ref, !Sub, ...) as plain values."""


CfnLoader.add_multi_constructor("!", lambda loader, suffix, node: None)


def template() -> dict:
    return yaml.load(TEMPLATE.read_text(), Loader=CfnLoader)


def workflow(path: Path) -> dict:
    data = yaml.safe_load(path.read_text())
    data["on"] = data.pop(True, data.get("on"))  # YAML 1.1 reads `on` as true
    return data


def steps(data: dict):
    if "runs" in data:  # a composite action
        yield from data["runs"]["steps"]
        return
    for job in data["jobs"].values():
        yield from job.get("steps", [])


def test_the_template_never_defines_the_anthropic_key():
    # the key comes from SSM; a value or a reference here would put it in the environment
    assert "ANTHROPIC_API_KEY" not in TEMPLATE.read_text()
    variables = template()["Resources"]["AskFunction"]["Properties"]["Environment"]["Variables"]
    assert "ANP_AGENT_API_KEY_PARAMETER" in variables


def test_sam_build_passes_no_build_arguments():
    meta = template()["Resources"]["AskFunction"]["Metadata"]
    assert meta["Dockerfile"] == "Dockerfile" and meta["DockerContext"] == ".."
    assert set(meta) <= {"Dockerfile", "DockerContext", "DockerTag"}


def test_the_ci_build_is_the_deploy_build():
    # one build, in the shared action, for CI and for the deploy
    build = next(s for s in steps(yaml.safe_load(IMAGE_ACTION.read_text()))
                 if s.get("uses", "").startswith("docker/build-push-action@"))
    inputs = build["with"]
    assert inputs["context"] == "." and inputs["platforms"] == "linux/arm64"
    for changes_the_image in ("build-args", "target", "file", "build-contexts", "secrets"):
        assert changes_the_image not in inputs
    # the only addition: the deploy's commit as a label (config only; docs/adr/0005)
    assert "org.opencontainers.image.revision={0}', inputs.revision" in inputs["labels"]
    # one platform, no attestations: Lambda takes a single manifest, not an index
    assert inputs["provenance"] is False and inputs["sbom"] is False
    for path, job in ((IMAGE_WORKFLOW, "image"), (DEPLOY_WORKFLOW, "plan")):
        data = workflow(path)
        assert data["jobs"][job]["runs-on"] == "ubuntu-24.04-arm"
        uses = [s.get("uses") for s in data["jobs"][job]["steps"]]
        assert "./.github/actions/image-check" in uses, path.name
        assert not any(u and u.startswith("docker/build-push-action@") for u in uses)
        check = next(s for s in data["jobs"][job]["steps"]
                     if s.get("uses") == "./.github/actions/image-check")
        # CI builds what sam build builds; the deploy labels it with its commit
        expected = {"revision": "${{ github.sha }}"} if path == DEPLOY_WORKFLOW else {}
        assert {k: v for k, v in check["with"].items() if k == "revision"} == expected


@pytest.mark.parametrize("path", PINNED, ids=lambda p: p.name)
def test_workflow_rules(path):
    raw = yaml.safe_load(path.read_text())
    data = workflow(path) if "jobs" in raw else raw  # a workflow, or the composite action
    if path in READ_ONLY_WORKFLOWS:
        assert data["permissions"] == {"contents": "read"}
        for job in data["jobs"].values():
            assert "permissions" not in job
    if "on" in data:
        assert "pull_request_target" not in data["on"]
    lines = path.read_text().splitlines()
    for line in lines:
        if m := re.search(r"uses:\s*(\S+)", line):
            if m.group(1).startswith("./.github/actions/"):  # this repository, this commit
                continue
            assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", m.group(1)), line
            assert re.search(r"#\s*v\d", line), f"no version comment: {line}"
    for step in steps(data):
        if step.get("uses", "").startswith("actions/checkout@"):
            assert step.get("with", {}).get("persist-credentials") is False, \
                f"checkout without persist-credentials: false: {step}"


def test_the_image_jobs_use_no_secret():
    assert "secrets." not in IMAGE_WORKFLOW.read_text()
    assert "secrets." not in IMAGE_ACTION.read_text()
    assert "environment" not in workflow(IMAGE_WORKFLOW)["jobs"]["image"]


def test_exceptions_carry_a_reason_and_expire_within_90_days():
    entries = yaml.safe_load(TRIVYIGNORE.read_text()).get("vulnerabilities") or []
    for e in entries:
        assert e.get("id") and e.get("purls"), e
        assert str(e.get("statement") or "").strip(), f"{e['id']}: no statement"
        added, expires = e.get("added"), e.get("expired_at")
        assert isinstance(added, dt.date) and isinstance(expires, dt.date), e["id"]
        assert 0 < (expires - added).days <= MAX_EXCEPTION_DAYS, e["id"]


def finding(severity, fixed="", pkg="glibc", vid="CVE-2026-1"):
    return {"VulnerabilityID": vid, "PkgName": pkg, "InstalledVersion": "1",
            "FixedVersion": fixed, "Severity": severity}


REPORT = {"Results": [
    {"Target": "img (amazon 2023)", "Class": "os-pkgs", "Vulnerabilities": [
        finding("MEDIUM", "2", vid="CVE-2026-2"),
        finding("HIGH", "2"),
        finding("CRITICAL", "", pkg="krb5-libs", vid="CVE-2026-3")]},
    {"Target": "Python", "Class": "lang-pkgs", "Vulnerabilities": [
        {**finding("HIGH", "2.8.0", pkg="urllib3", vid="CVE-2026-4"),
         "PkgPath": "var/lang/lib/python3.13/site-packages/urllib3-2.7.0.dist-info/METADATA"}],
     "ExperimentalModifiedFindings": [
         {"Statement": "not reachable", "Finding": {"VulnerabilityID": "CVE-2026-5",
                                                    "PkgName": "msgpack"}}]},
]}


def test_the_gate_rule_is_high_or_critical_with_a_fix():
    assert scan_summary.blocks(finding("HIGH", "2"))
    assert scan_summary.blocks(finding("CRITICAL", "2"))
    assert not scan_summary.blocks(finding("CRITICAL", ""))
    assert not scan_summary.blocks(finding("MEDIUM", "2"))


def test_the_summary_lists_failing_findings_first_and_the_accepted_ones():
    out = scan_summary.render(REPORT, {"Version": "0.76.2", "VulnerabilityDB": {
        "UpdatedAt": "2026-12-09T13:20:02.07Z"}})
    assert "Trivy 0.76.2, vulnerability database of 2026-12-09 13:20 UTC." in out
    assert "**2 of 4 findings fail the gate**" in out
    rows = [line for line in out.splitlines() if line.startswith(("| ❌", "| recorded"))]
    assert [r.split(" | ")[2] for r in rows] == ["glibc", "urllib3", "krb5-libs", "glibc"]
    assert "| no fix | CVE-2026-3 | OS |" in out
    assert "urllib3-2.7.0.dist-info/METADATA |" in out
    assert "- CVE-2026-5 (msgpack): not reachable" in out


def test_a_clean_report():
    assert "No findings." in scan_summary.render({"Results": [{"Target": "img"}]})
