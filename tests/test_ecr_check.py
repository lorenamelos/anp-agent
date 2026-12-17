"""The checks of the image in ECR, in the CD's plan (infra/ecr_check.py,
docs/adr/0005-continuous-delivery.md): the git-* tags of a digest name one commit, the image's
revision label is that commit, a single-platform manifest, the pushed image is the checked
one, and ECR's scan fails on any HIGH or CRITICAL."""

import datetime as dt
import json

import pytest

from infra import ecr_check

SHA = "1dd4579" + "0" * 33
DIGEST = "sha256:" + "a" * 64
CONFIG = "sha256:" + "c" * 64
OCI = "application/vnd.oci.image.manifest.v1+json"
INDEX = "application/vnd.oci.image.index.v1+json"


def described(tags, media=OCI):
    return {"imageDetails": [{"repositoryName": "anp-agent", "imageDigest": DIGEST,
                              "imageTags": tags, "imageManifestMediaType": media}]}


def test_one_git_tag_gives_the_commit():
    out = ecr_check.image(described([f"git-{SHA}-r20000000001-a2"]), commit=SHA)
    assert out == {"commit": SHA, "digest": DIGEST}


def test_attempts_of_one_commit_may_share_a_digest():
    # the build is reproducible: a re-run of one commit pushes the same digest again
    out = ecr_check.image(described([f"git-{SHA}-r1-a1", f"git-{SHA}-r1-a2"]), commit=SHA)
    assert out == {"commit": SHA, "digest": DIGEST}


def test_two_commits_never_share_a_digest():
    # Deploy #3 (run 49937069409): 3f3ccf2 changed only the CD's files and rebuilt 057f394's
    # image, before the image carried its commit as a label
    other = "3f3ccf2" + "0" * 33
    with pytest.raises(ecr_check.CheckFailed, match="one commit per digest"):
        ecr_check.image(described([f"git-{other}-r49937069409-a1",
                                   f"git-{SHA}-r49911792179-a1"]))


@pytest.mark.parametrize("tags", [
    [], ["askfunction-bfdeec4dff4e-latest"],
    [f"git-{SHA[:7]}-r1-a1"], [f"git-{SHA}"],
    [f"git-{SHA}-r1"],  # no attempt
    [f"git-{SHA}-r1-a1", f"git-{SHA}-r1"],  # one malformed among good ones
])
def test_well_formed_git_tags_only(tags):
    with pytest.raises(ecr_check.CheckFailed):
        ecr_check.image(described(tags))


def test_the_tag_must_be_of_the_commit():
    with pytest.raises(ecr_check.CheckFailed, match="not of commit"):
        ecr_check.image(described([f"git-{SHA}-r1-a1"]), commit="f" * 40)


def test_the_revision_label_must_be_the_commit():
    ecr_check.image(described([f"git-{SHA}-r1-a1"]), commit=SHA, revision=SHA)
    for label in ("", "f" * 40):  # missing (docker prints nothing), another commit
        with pytest.raises(ecr_check.CheckFailed, match="revision label"):
            ecr_check.image(described([f"git-{SHA}-r1-a1"]), commit=SHA, revision=label)


def test_a_single_platform_manifest():
    ecr_check.image(described([f"git-{SHA}-r1-a1"],
                              "application/vnd.docker.distribution.manifest.v2+json"))
    with pytest.raises(ecr_check.CheckFailed, match="single-platform"):
        ecr_check.image(described([f"git-{SHA}-r1-a1"], INDEX))
    with pytest.raises(ecr_check.CheckFailed, match="single-platform"):
        ecr_check.image(described([f"git-{SHA}-r1-a1"]),
                        manifest={"mediaType": INDEX, "manifests": []})


@pytest.mark.parametrize("local_id", [CONFIG, DIGEST])  # classic store; containerd store
def test_the_pushed_image_is_the_checked_one(local_id):
    manifest = {"mediaType": OCI, "config": {"digest": CONFIG}, "layers": []}
    ecr_check.image(described([f"git-{SHA}-r1-a1"]), manifest=manifest, local_id=local_id)
    with pytest.raises(ecr_check.CheckFailed, match="not the local image"):
        ecr_check.image(described([f"git-{SHA}-r1-a1"]), manifest=manifest,
                        local_id="sha256:" + "d" * 64)


def findings(*found, status="COMPLETE"):
    return {"imageScanStatus": {"status": status, "description": "x"},
            "imageScanFindings": {"findings": [
                {"name": name, "severity": severity,
                 "attributes": [{"key": "package_name", "value": "glibc"},
                                {"key": "package_version", "value": "2.34"}]}
                for name, severity in found]}}


def test_any_high_or_critical_fails_fixed_or_not():
    failing, summary = ecr_check.scan(findings(("CVE-2026-1", "HIGH"),
                                               ("CVE-2026-2", "MEDIUM"),
                                               ("CVE-2026-3", "CRITICAL")), set())
    assert [f["name"] for f in failing] == ["CVE-2026-1", "CVE-2026-3"]
    assert "| HIGH | CVE-2026-1 | glibc 2.34 |" in summary


def test_an_accepted_finding_passes():
    failing, summary = ecr_check.scan(findings(("CVE-2026-1", "HIGH")), {"CVE-2026-1"})
    assert failing == [] and "No HIGH or CRITICAL" in summary


def test_an_unfinished_scan_fails():
    with pytest.raises(ecr_check.CheckFailed, match="ECR scan FAILED"):
        ecr_check.scan(findings(status="FAILED"), set())


def test_accepted_ids_skip_expired_entries(tmp_path):
    path = tmp_path / ".trivyignore.yaml"
    path.write_text("vulnerabilities:\n"
                    "  - id: CVE-2026-1\n    expired_at: 2027-01-31\n"
                    "  - id: CVE-2026-2\n    expired_at: 2026-12-01\n")
    assert ecr_check.accepted_ids(path, dt.date(2026, 12, 14)) == {"CVE-2026-1"}
    path.write_text("vulnerabilities: []\n")
    assert ecr_check.accepted_ids(path, dt.date(2026, 12, 14)) == set()


def test_accepted_ids_reach_the_scan_as_json(tmp_path, capsys):
    # `accepted` (pyyaml) runs before the AWS credentials; `scan` reads its JSON
    ignore = tmp_path / ".trivyignore.yaml"
    ignore.write_text("vulnerabilities:\n  - id: CVE-2026-1\n    expired_at: 2999-01-01\n")
    assert ecr_check.main(["accepted", str(ignore)]) == 0
    accepted = tmp_path / "accepted.json"
    accepted.write_text(capsys.readouterr().out)
    assert json.loads(accepted.read_text()) == ["CVE-2026-1"]
    report = tmp_path / "findings.json"
    report.write_text(json.dumps(findings(("CVE-2026-1", "HIGH"))))
    assert ecr_check.main(["scan", str(report), "--accepted", str(accepted)]) == 0
    report.write_text(json.dumps(findings(("CVE-2026-9", "HIGH"))))
    assert ecr_check.main(["scan", str(report), "--accepted", str(accepted)]) == 1
