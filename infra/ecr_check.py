"""Checks of the image in ECR, in the CD's `plan` (docs/adr/0005-continuous-delivery.md).

    python3 infra/ecr_check.py accepted .trivyignore.yaml > ACCEPTED.json   # needs pyyaml
    python3 infra/ecr_check.py image DESCRIBE_IMAGES.json [--commit SHA] [--revision SHA]
        [--manifest RAW.json --local-id ID]
    python3 infra/ecr_check.py scan FINDINGS.json [--accepted ACCEPTED.json]

`image` reads `aws ecr describe-images` of one digest:
- `git-<sha>-r<run_id>-a<attempt>` tags of one commit: they say which commit the image was
  built from, and a rollback takes its `AgentCommit` from the `git-<sha>-` prefix. Each
  attempt has its own tag, so a re-run never moves one. The build is reproducible: a re-run
  of one commit can push the same digest again, under its own tag;
- with `--revision` (the local image's `org.opencontainers.image.revision` label), that the
  label is that commit: it keeps two commits from sharing a digest;
- a single-platform manifest, which Lambda needs (not an index);
- with `--manifest` (`aws ecr batch-get-image`'s `imageManifest`) and `--local-id` (the
  local image's id), that ECR has the image that was smoke-tested and scanned: its config, or with
  the containerd image store its manifest, is that id.
Prints `commit=` and `digest=` lines for `$GITHUB_OUTPUT`.

`accepted` turns `.trivyignore.yaml` into the JSON list of the ids not expired today. The CD
runs it before it has AWS credentials: it is the only part that needs a downloaded package
(pyyaml), and no downloaded code runs once the credentials are there (ADR 0005).

`scan` reads `aws ecr describe-image-scan-findings` (ECR's basic scan on push). It fails on
any HIGH or CRITICAL finding, fixed or not: the basic scan does not say whether there is a
fix, so the Trivy rule (with a fix only) cannot apply. A finding in the `accepted` list
passes. Prints a Markdown summary. `image` and `scan` need nothing but the standard library.

Exits 0 when the check passes, 1 when not, with the reason on stderr.
"""

import argparse
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path

SINGLE_PLATFORM = {"application/vnd.oci.image.manifest.v1+json",
                   "application/vnd.docker.distribution.manifest.v2+json"}
GIT_TAG = re.compile(r"git-([0-9a-f]{40})-r([0-9]+)-a([0-9]+)")
BLOCKING = ("CRITICAL", "HIGH")


class CheckFailed(Exception):
    pass


def image(described: dict, commit: str | None = None, manifest: dict | None = None,
          local_id: str | None = None, revision: str | None = None) -> dict[str, str]:
    details = described.get("imageDetails", [])
    if len(details) != 1:
        raise CheckFailed(f"expected one image, ECR returned {len(details)}")
    d = details[0]
    git_tags = [t for t in d.get("imageTags", []) if t.startswith("git-")]
    if not git_tags:
        raise CheckFailed(f"no git-* tag on {d.get('imageDigest')}")
    for tag in git_tags:
        if not GIT_TAG.fullmatch(tag):
            raise CheckFailed(f"tag {tag} is not git-<40-hex sha>-r<run id>-a<attempt>")
    commits = {GIT_TAG.fullmatch(t).group(1) for t in git_tags}
    if len(commits) != 1:
        raise CheckFailed(f"one commit per digest: {d.get('imageDigest')} has {git_tags}")
    image_commit = commits.pop()
    if commit is not None and image_commit != commit:
        raise CheckFailed(f"tags {git_tags} are not of commit {commit}")
    if revision is not None and revision != image_commit:
        raise CheckFailed(f"the image's org.opencontainers.image.revision label is "
                          f"{revision or 'missing'}, not {image_commit}")
    media = d.get("imageManifestMediaType")
    if media not in SINGLE_PLATFORM:
        raise CheckFailed(f"not a single-platform manifest: {media}")
    if manifest is not None:
        if manifest.get("mediaType") not in SINGLE_PLATFORM or "manifests" in manifest:
            raise CheckFailed(f"the registry serves a {manifest.get('mediaType')}, "
                              "not a single-platform manifest")
        if local_id is not None:
            config = manifest.get("config", {}).get("digest")
            if local_id not in (config, d.get("imageDigest")):
                raise CheckFailed(f"the pushed image (config {config}) is not the local image "
                                  f"that was checked ({local_id})")
    return {"commit": image_commit, "digest": d["imageDigest"]}


def accepted_ids(path: Path, today: dt.date) -> set[str]:
    import yaml  # only `accepted` needs it; it runs before the AWS credentials

    entries = yaml.safe_load(path.read_text()).get("vulnerabilities") or []
    return {e["id"] for e in entries
            if isinstance(e.get("expired_at"), dt.date) and e["expired_at"] > today}


def scan(findings: dict, accepted: set[str]) -> tuple[list[dict], str]:
    """(the failing findings, a Markdown summary)."""
    status = findings.get("imageScanStatus", {})
    if status.get("status") != "COMPLETE":
        raise CheckFailed(f"ECR scan {status.get('status')}: {status.get('description')}")
    result = findings.get("imageScanFindings", {})
    found = result.get("findings", [])
    failing = [f for f in found if f.get("severity") in BLOCKING
               and f.get("name") not in accepted]
    counts = result.get("findingSeverityCounts", {})
    lines = ["### ECR scan on push (basic)", "",
             f"Scanned {result.get('imageScanCompletedAt', '?')}, vulnerability data of "
             f"{result.get('vulnerabilitySourceUpdatedAt', '?')}. "
             + (", ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or "No findings."),
             ""]
    if failing:
        lines += [(f"**{len(failing)} HIGH or CRITICAL finding(s) fail the plan** "
                   "(ADR 0005: any HIGH, fixed or not):"), "",
                  "| Severity | Finding | Package |", "|---|---|---|"]
        for f in failing:
            attrs = {a.get("key"): a.get("value") for a in f.get("attributes", [])}
            pkg = f"{attrs.get('package_name', '?')} {attrs.get('package_version', '')}"
            lines.append(f"| {f.get('severity')} | {f.get('name')} | {pkg.strip()} |")
    else:
        lines.append("No HIGH or CRITICAL finding outside `.trivyignore.yaml`.")
    return failing, "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="command", required=True)
    a = sub.add_parser("image")
    a.add_argument("described", type=Path)
    a.add_argument("--commit")
    a.add_argument("--revision")
    a.add_argument("--manifest", type=Path)
    a.add_argument("--local-id")
    b = sub.add_parser("scan")
    b.add_argument("findings", type=Path)
    b.add_argument("--accepted", type=Path, help="the JSON list `accepted` wrote")
    c = sub.add_parser("accepted")
    c.add_argument("trivyignore", type=Path)
    args = ap.parse_args(argv)
    prefix = "::error::" if os.environ.get("GITHUB_ACTIONS") == "true" else ""
    try:
        if args.command == "image":
            manifest = json.loads(args.manifest.read_text()) if args.manifest else None
            out = image(json.loads(args.described.read_text()), args.commit, manifest,
                        args.local_id, args.revision)
            for k, v in out.items():
                print(f"{k}={v}")
            return 0
        if args.command == "accepted":
            print(json.dumps(sorted(accepted_ids(args.trivyignore, dt.date.today()))))
            return 0
        accepted = set(json.loads(args.accepted.read_text())) if args.accepted else set()
        failing, summary = scan(json.loads(args.findings.read_text()), accepted)
        sys.stdout.write(summary)
        if failing:
            print(f"{prefix}ECR scan: {len(failing)} HIGH or CRITICAL finding(s)",
                  file=sys.stderr)
            return 1
        return 0
    except CheckFailed as e:
        print(f"{prefix}{e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
