"""The check between the CD's `plan` and the approval (docs/adr/0005-continuous-delivery.md).

A change set may change only what the CD is for: the function's image and the commit in its
environment. Anything else is a structural change, deployed by hand with the manual role
(README, "Plan B"). The allowlist comes from the change sets of the real deploys:

- `AskFunction`: Modify, no replacement, only `/Properties/Code/ImageUri` and
  `/Properties/Environment/Variables/ANP_AGENT_COMMIT`. Its other properties must be equal
  before and after. Its `Metadata` is never compared: `sam build` writes an absolute
  `DockerContext` there, the CD sends the template as it is in the repository.
- `AskApi`: Modify, no replacement, one detail only: `Body`, Dynamic, caused by
  `AskFunction.Arn` (CloudFormation cannot know the ARN stays the same until it executes).
  Its properties must be equal before and after.
- Any resource whose only change is its `Metadata` (on 2026-12-14, `sam build`'s
  `SamResourceId` going away from every resource): no property changes, so nothing to
  compare.

    python3 infra/changeset_check.py WITH_VALUES.json WITHOUT_VALUES.json \
        [--image-uri URI] [--agent-commit SHA]

The two files are `aws cloudformation describe-change-set` of the same change set, with and
without `--include-property-values`: the first has the paths and the values, the second lists
resources the first can leave out (on 2026-12-10, `AskApi`). Prints a Markdown summary on
stdout. Exits 0 when the change set may go to approval; 1 when not, with the reason on
stderr: "structural change: deploy manually", "no changes", or another one.
"""

import argparse
import copy
import json
import os
import sys
from pathlib import Path

STRUCTURAL = "structural change: deploy manually"
NO_CHANGES = "no changes"
NOT_PLANNED = "the change set does not deploy the planned image and commit"

FUNCTION = "AskFunction"
API = "AskApi"
IMAGE_PATH = "/Properties/Code/ImageUri"
COMMIT_PATH = "/Properties/Environment/Variables/ANP_AGENT_COMMIT"
# CloudFormation's StatusReason for an empty change set (create-change-set and the older text)
EMPTY_REASONS = ("didn't contain changes", "No updates are to be performed")


def _context(text: str | None) -> dict | None:
    try:
        return json.loads(text) if text else None
    except json.JSONDecodeError:
        return None


def _without_cd_fields(properties: dict) -> dict:
    """The function's properties minus the two the CD may change."""
    p = copy.deepcopy(properties)
    p.get("Code", {}).pop("ImageUri", None)
    if not p.get("Code"):
        p.pop("Code", None)
    p.get("Environment", {}).get("Variables", {}).pop("ANP_AGENT_COMMIT", None)
    return p


def _is_metadata(detail: dict) -> bool:
    return detail.get("Target", {}).get("Attribute") == "Metadata"


def metadata_only(rc: dict) -> bool:
    return rc.get("Scope") == ["Metadata"] and all(map(_is_metadata, rc.get("Details", [])))


def same_properties(rc: dict, where: str) -> list[str]:
    """Properties equal before and after, when the description has them."""
    if "BeforeContext" not in rc and "AfterContext" not in rc:
        return []
    before, after = _context(rc.get("BeforeContext")), _context(rc.get("AfterContext"))
    if before is None or after is None:
        return [f"{where}: no readable before and after to compare"]
    b, a = before.get("Properties", {}), after.get("Properties", {})
    changed = sorted(k for k in set(b) | set(a) if b.get(k) != a.get(k))
    return [f"{where}: properties change: {', '.join(changed)}"] if changed else []


def function_problems(rc: dict, where: str) -> list[str]:
    problems = []
    if rc.get("ResourceType") != "AWS::Lambda::Function":
        problems.append(f"{where}: unexpected type")
    if not set(rc.get("Scope", [])) <= {"Properties", "Metadata"}:
        problems.append(f"{where}: scope {rc.get('Scope')}")
    for d in rc.get("Details", []):
        t = d.get("Target", {})
        if _is_metadata(d):
            continue
        name = f"{t.get('Attribute')}.{t.get('Name')}"
        if t.get("Attribute") != "Properties" or t.get("Name") not in ("Code", "Environment"):
            problems.append(f"{where}: changes {name}")
        elif t.get("RequiresRecreation") != "Never":
            problems.append(f"{where}: {name} requires recreation {t.get('RequiresRecreation')}")
        elif "Path" in t and t["Path"] not in (IMAGE_PATH, COMMIT_PATH):
            problems.append(f"{where}: changes {t['Path']}")
    if "BeforeContext" in rc or "AfterContext" in rc:
        before, after = _context(rc.get("BeforeContext")), _context(rc.get("AfterContext"))
        if before is None or after is None:
            problems.append(f"{where}: no readable before and after to compare")
        else:
            b = _without_cd_fields(before.get("Properties", {}))
            a = _without_cd_fields(after.get("Properties", {}))
            changed = sorted(k for k in set(b) | set(a) if b.get(k) != a.get(k))
            if changed:
                problems.append(f"{where}: properties other than the image and the commit "
                                f"change: {', '.join(changed)}")
    return problems


def api_problems(rc: dict, where: str) -> list[str]:
    problems = []
    if rc.get("ResourceType") != "AWS::ApiGateway::RestApi":
        problems.append(f"{where}: unexpected type")
    if not set(rc.get("Scope", [])) <= {"Properties", "Metadata"}:
        problems.append(f"{where}: scope {rc.get('Scope')}")
    details = [d for d in rc.get("Details", []) if not _is_metadata(d)]
    expected = {"Attribute": "Properties", "Name": "Body", "RequiresRecreation": "Never"}
    if len(details) > 1:
        problems.append(f"{where}: {len(details)} property details, only the Body caused by "
                        f"{FUNCTION}.Arn is allowed")
    for d in details:
        t = d.get("Target", {})
        if ({k: t.get(k) for k in expected} != expected or d.get("Evaluation") != "Dynamic"
                or d.get("ChangeSource") != "ResourceAttribute"
                or d.get("CausingEntity") != f"{FUNCTION}.Arn"):
            problems.append(f"{where}: changes {t.get('Attribute')}.{t.get('Name')} "
                            f"({d.get('Evaluation')}, {d.get('ChangeSource')}, "
                            f"{d.get('CausingEntity')})")
    return problems + same_properties(rc, where)


def change_problems(change: dict) -> list[str]:
    if change.get("Type") != "Resource":
        return [f"a change of type {change.get('Type')}"]
    rc = change.get("ResourceChange", {})
    lid = rc.get("LogicalResourceId")
    where = f"{rc.get('Action')} {lid} ({rc.get('ResourceType')})"
    problems = []
    if rc.get("Action") != "Modify":
        problems.append(f"{where}: action {rc.get('Action')}")
    if rc.get("Replacement") != "False":
        problems.append(f"{where}: Replacement {rc.get('Replacement')}")
    if metadata_only(rc):
        return problems + same_properties(rc, where)
    if lid not in (FUNCTION, API):
        return problems + [f"{where}: not a resource the CD may change"]
    check = function_problems if lid == FUNCTION else api_problems
    return problems + check(rc, where)


def _after(with_values: dict) -> dict:
    for change in with_values.get("Changes", []):
        rc = change.get("ResourceChange", {})
        if rc.get("LogicalResourceId") == FUNCTION:
            return (_context(rc.get("AfterContext")) or {}).get("Properties", {})
    return {}


def planned_problems(with_values: dict, image_uri: str | None,
                     agent_commit: str | None) -> list[str]:
    """The change set deploys this image and this commit, in its parameters and in the
    function's properties after the change."""
    params = {p.get("ParameterKey"): p.get("ParameterValue")
              for p in with_values.get("Parameters", [])}
    after = _after(with_values)
    got = {"ImageUri": (params.get("ImageUri"), after.get("Code", {}).get("ImageUri")),
           "AgentCommit": (params.get("AgentCommit"),
                           after.get("Environment", {}).get("Variables", {})
                           .get("ANP_AGENT_COMMIT"))}
    problems = []
    for key, want in (("ImageUri", image_uri), ("AgentCommit", agent_commit)):
        if want is None:
            continue
        param, prop = got[key]
        if param != want:
            problems.append(f"parameter {key} is {short(param)}, planned {short(want)}")
        if prop is not None and prop != want:
            problems.append(f"{FUNCTION} gets {key} {short(prop)}, planned {short(want)}")
    return problems


def verdict(with_values: dict, without_values: dict, image_uri: str | None = None,
            agent_commit: str | None = None) -> tuple[str | None, list[str]]:
    """(None, []) when the change set may go to approval; else (reason, details)."""
    ids = {with_values.get("ChangeSetId"), without_values.get("ChangeSetId")}
    if len(ids) != 1:
        return "the two descriptions are of different change sets", sorted(map(str, ids))
    status, reason = with_values.get("Status"), with_values.get("StatusReason") or ""
    if status == "FAILED":
        if any(r in reason for r in EMPTY_REASONS):
            return NO_CHANGES, []
        return f"the change set failed: {reason}", []
    if status != "CREATE_COMPLETE":
        return f"the change set is {status}", []
    changes = with_values.get("Changes", []) + without_values.get("Changes", [])
    if not changes:
        return NO_CHANGES, []
    if with_values.get("ExecutionStatus") != "AVAILABLE":
        return f"the change set cannot be executed: {with_values.get('ExecutionStatus')}", []
    problems = sorted({p for c in changes for p in change_problems(c)})
    if problems:
        return STRUCTURAL, problems
    problems = planned_problems(with_values, image_uri, agent_commit)
    if problems:
        return NOT_PLANNED, problems
    return None, []


def short(value) -> str:
    """An image URI without the registry (it holds the account id), a long digest cut."""
    if not isinstance(value, str):
        return str(value)
    value = value.rsplit("/", 1)[-1] if ".dkr.ecr." in value else value
    if "@sha256:" in value:
        name, digest = value.split("@sha256:")
        return f"{name}@sha256:{digest[:12]}…"
    return value


def render(with_values: dict, without_values: dict, reason: str | None,
           problems: list[str]) -> str:
    name = with_values.get("ChangeSetName") or without_values.get("ChangeSetName") or "?"
    lines = [f"### Change set `{name}`", ""]
    rows, seen = [], set()
    for change in without_values.get("Changes", []) + with_values.get("Changes", []):
        rc = change.get("ResourceChange", {})
        key = rc.get("LogicalResourceId")
        if key in seen:
            continue
        seen.add(key)
        rows.append(f"| {rc.get('Action')} | {key} | {rc.get('ResourceType')} | "
                    f"{rc.get('Replacement')} |")
    if rows:
        lines += ["| Action | Resource | Type | Replacement |", "|---|---|---|---|", *rows, ""]
    # the values where there are some; the other description only for what they leave out
    # (on 2026-12-14, AskApi's Body was only in the description without values)
    named = {(c.get("ResourceChange", {}).get("LogicalResourceId"), d.get("Target", {})
              .get("Attribute"), d.get("Target", {}).get("Name"))
             for c in with_values.get("Changes", [])
             for d in c.get("ResourceChange", {}).get("Details", [])}
    sources = [(c, None) for c in with_values.get("Changes", [])] + [
        (c, named) for c in without_values.get("Changes", [])]
    details = []
    for change, skip in sources:
        rc = change.get("ResourceChange", {})
        lid = rc.get("LogicalResourceId")
        for d in rc.get("Details", []):
            t = d.get("Target", {})
            if skip is not None and (_is_metadata(d) or (lid, t.get("Attribute"),
                                                         t.get("Name")) in skip):
                continue
            ignored = " (not compared)" if t.get("Attribute") == "Metadata" else ""
            if "Path" in t:
                after = ("(removed)" if t.get("AttributeChangeType") == "Remove"
                         else f"`{short(t.get('AfterValue'))}`")
                text = (f"- `{lid}` `{t['Path']}`: `{short(t.get('BeforeValue'))}` → "
                        f"{after}{ignored}")
            else:
                cause = f", caused by `{d['CausingEntity']}`" if d.get("CausingEntity") else ""
                text = (f"- `{lid}` {t.get('Attribute')} `{t.get('Name')}`: "
                        f"{d.get('Evaluation')}{cause}{ignored}")
            if text not in details:
                details.append(text)
    if details:
        lines += ["**Before → after:**", *details, ""]
    if reason is None:
        lines.append("✅ Only the image and the commit change: the change set may go to "
                     "approval.")
    else:
        lines.append(f"❌ **{reason}**")
        lines += [f"- {p}" for p in problems]
        if reason == STRUCTURAL:
            lines += ["", "Deploy it by hand, with the manual role (README, \"Plan B\")."]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("with_values", type=Path)
    ap.add_argument("without_values", type=Path)
    ap.add_argument("--image-uri")
    ap.add_argument("--agent-commit")
    args = ap.parse_args(argv)
    with_values = json.loads(args.with_values.read_text())
    without_values = json.loads(args.without_values.read_text())
    reason, problems = verdict(with_values, without_values, args.image_uri, args.agent_commit)
    sys.stdout.write(render(with_values, without_values, reason, problems))
    if reason is None:
        return 0
    prefix = "::error::" if os.environ.get("GITHUB_ACTIONS") == "true" else ""
    print(f"{prefix}{reason}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
