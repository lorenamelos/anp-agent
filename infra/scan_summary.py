"""The image scan's summary for the job page, in Markdown, from Trivy's JSON report.

    python3 infra/scan_summary.py trivy.json [--db trivy-version.json] >> "$GITHUB_STEP_SUMMARY"

Every finding is listed; the ones the gate fails on (HIGH or CRITICAL with a fixed version)
are marked. The gate itself is Trivy's own (--severity HIGH,CRITICAL --ignore-unfixed
--exit-code 1, in .github/workflows/image.yml): this only reports, and always exits 0.
Standard library only: it runs on the runner's python3, outside the project's environment.
Rules and exceptions: docs/adr/0004-image-checks-in-ci.md.
"""

import argparse
import json
import sys
from pathlib import Path

BLOCKING = ("CRITICAL", "HIGH")
ORDER = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN")


def blocks(finding: dict) -> bool:
    return finding.get("Severity") in BLOCKING and bool(finding.get("FixedVersion"))


def findings(report: dict) -> list[dict]:
    out = []
    for result in report.get("Results") or []:
        for f in result.get("Vulnerabilities") or []:
            where = "OS" if result.get("Class") == "os-pkgs" else result.get("Target", "")
            out.append({**f, "Where": f.get("PkgPath") or where})
    rank = {s: i for i, s in enumerate(ORDER)}
    return sorted(out, key=lambda f: (not blocks(f), rank.get(f.get("Severity"), len(ORDER)),
                                      f.get("PkgName", ""), f.get("VulnerabilityID", "")))


def suppressed(report: dict) -> list[dict]:
    """Findings left out by .trivyignore.yaml, with the statement that justified it."""
    out = []
    for result in report.get("Results") or []:
        for m in result.get("ExperimentalModifiedFindings") or []:
            f = m.get("Finding") or {}
            out.append({"id": f.get("VulnerabilityID", "?"), "pkg": f.get("PkgName", "?"),
                        "statement": m.get("Statement", "")})
    return out


def cell(text: object) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ")


def render(report: dict, db: dict | None = None) -> str:
    found = findings(report)
    blocking = [f for f in found if blocks(f)]
    lines = ["### Vulnerability scan", ""]
    if db:
        vdb = db.get("VulnerabilityDB") or {}
        lines.append(f"Trivy {db.get('Version', '?')}, vulnerability database of "
                     f"{vdb.get('UpdatedAt', '?')[:16].replace('T', ' ')} UTC.")
        lines.append("")
    if blocking:
        lines.append(f"**{len(blocking)} of {len(found)} findings fail the gate** "
                     "(HIGH or CRITICAL with a fix).")
    elif found:
        lines.append(f"{len(found)} findings, none HIGH or CRITICAL with a fix: recorded, "
                     "the gate passes.")
    else:
        lines.append("No findings.")
    if found:
        lines += ["", "| Gate | Severity | Package | Installed | Fixed in | Vulnerability | Where |",
                  "|---|---|---|---|---|---|---|"]
        for f in found:
            lines.append("| " + " | ".join(cell(x) for x in (
                "❌ fails" if blocks(f) else "recorded", f.get("Severity"), f.get("PkgName"),
                f.get("InstalledVersion"), f.get("FixedVersion") or "no fix",
                f.get("VulnerabilityID"), f.get("Where"))) + " |")
    ignored = suppressed(report)
    if ignored:
        lines += ["", "Accepted in `.trivyignore.yaml`:", ""]
        lines += [f"- {cell(i['id'])} ({cell(i['pkg'])}): {cell(i['statement'])}"
                  for i in ignored]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("report", type=Path)
    parser.add_argument("--db", type=Path, help="the output of `trivy version --format json`")
    args = parser.parse_args(argv)
    db = json.loads(args.db.read_text()) if args.db and args.db.exists() else None
    sys.stdout.write(render(json.loads(args.report.read_text()), db))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
