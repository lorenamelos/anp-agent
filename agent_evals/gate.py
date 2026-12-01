"""The evals gate (docs/adr/0001-evals-gate-in-ci.md): reads eval result files, applies the
rule in gate_cases.yaml, writes a markdown summary and exits 0 (green) or 1 (red).
Offline: it calls nothing. The workflow asks it for the runner's arguments too, so the cases,
repeats and cost caps live in gate_cases.yaml only.

    python -m agent_evals.gate args --suite subset --instrument v3
    python -m agent_evals.gate retry-args --instrument v3 agent_evals/results/*.jsonl
    python -m agent_evals.gate check --suite subset --runner-exit v3=0 agent_evals/results/*.jsonl

Subset: a case is green if it passed, or if it failed and passed its one retry ("passed on
retry"). Full suite: an instrument is green at min_passed answers or more. Two kinds of red,
reported apart:
- regression: the grader (or the harness's tool check) failed the answer;
- infrastructure: a runner exited non-zero, an answer ended in status error or
  tool_unavailable, the grader gave no verdict, an answer is missing (--max-usd cut the run,
  or the runner stopped), or a result file cannot be read.
Records labelled "retry" (the runner's --label) are retries; all others are first runs.
"""

import argparse
import json
import math
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "agent_evals" / "gate_cases.yaml"
BASELINES = ROOT / "agent_evals" / "baselines"
RETRY = "retry"
INFRA_STATUSES = ("error", "tool_unavailable")
NO_VERDICT = "GRADER DID NOT CALL grade"  # the vendored grader's reason when it gives none


def min_passed(answers: int, baseline_passed: int, false_alarm: float) -> int:
    """The full suite's threshold: green at this many passes or more. Binomial with p = the
    baseline pass rate; red below it with probability at most `false_alarm` at that rate."""
    p = baseline_passed / answers
    cdf, k = 0.0, -1
    while k + 1 <= answers:
        step = math.comb(answers, k + 1) * p ** (k + 1) * (1 - p) ** (answers - k - 1)
        if cdf + step > false_alarm:
            break
        cdf, k = cdf + step, k + 1
    return k + 1


def load_config(path: Path = CONFIG) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def instrument_cases(instrument: str) -> list[str]:
    """Case ids of an instrument, from the runner's own cases files."""
    from agent_evals.run_agent_evals import INSTRUMENTS

    return [c["id"] for c in yaml.safe_load(INSTRUMENTS[instrument][0].read_text())]


def load_records(paths: list[Path]) -> tuple[list[dict], list[str]]:
    """Records of every file, and a problem line for each file or line that cannot be read."""
    records, problems = [], []
    for p in paths:
        try:
            lines = Path(p).read_text(encoding="utf-8").splitlines()
        except OSError as e:
            problems.append(f"cannot read {Path(p).name}: {e.strerror}")
            continue
        for i, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                problems.append(f"{Path(p).name} line {i}: not valid JSON")
    return records, problems


def infra_reason(record: dict) -> str | None:
    """Why this answer has no real verdict, or None when the grader judged it."""
    if record.get("status") in INFRA_STATUSES:
        return f"status {record['status']}: {record.get('error') or 'no detail'}"
    if str(record.get("reason", "")).startswith(NO_VERDICT):
        return "the grader gave no verdict"
    return None


@dataclass
class Outcome:
    instrument: str
    case: str
    result: str  # passed | passed on retry | regression | infrastructure
    detail: str = ""
    records: list[dict] = field(default_factory=list)

    @property
    def green(self) -> bool:
        return self.result in ("passed", "passed on retry")


def _failure(record: dict) -> tuple[str, str]:
    reason = infra_reason(record)
    if reason:
        return "infrastructure", reason
    if not record.get("tool_ok", True):
        return "regression", "no anp-mcp tool called (harness tool check)"
    return "regression", f"{record.get('error_type', 'other')}: {record.get('reason', '')}"


def case_outcome(instrument: str, case: str, first: dict | None,
                 retry: dict | None) -> Outcome:
    """The subset rule for one case: its first answer, then its retry if it failed."""
    if first is None:
        return Outcome(instrument, case, "infrastructure",
                       "missing: incomplete run, no answer recorded (--max-usd cut the run, "
                       "or the runner stopped)")
    if first.get("passed"):
        return Outcome(instrument, case, "passed", records=[first])
    if retry is None:
        kind, detail = _failure(first)
        return Outcome(instrument, case, kind, f"{detail} (no retry recorded)", [first])
    if retry.get("passed"):
        return Outcome(instrument, case, "passed on retry",
                       f"first: {_failure(first)[1]}", [first, retry])
    kind, detail = _failure(retry)
    return Outcome(instrument, case, kind, f"failed twice; retry: {detail}", [first, retry])


def _by_case(records: list[dict], instrument: str, retry: bool) -> dict[str, dict]:
    out = {}
    for r in records:
        if r.get("instrument") == instrument and (r.get("label") == RETRY) == retry:
            out.setdefault(r.get("case"), r)  # the first answer of a case counts
    return out


@dataclass
class Verdict:
    suite: str
    green: bool
    regressions: list[str]
    infrastructure: list[str]
    sections: list[str]


def subset_verdict(config: dict, records: list[dict], problems: list[str],
                   runner_exits: dict[str, int]) -> Verdict:
    regressions, infra, sections = [], list(problems), []
    infra += [f"runner {name} exited {code}" for name, code in runner_exits.items() if code]
    for instrument, cases in config["subset"]["cases"].items():
        firsts = _by_case(records, instrument, retry=False)
        retries = _by_case(records, instrument, retry=True)
        outcomes = [case_outcome(instrument, c["id"], firsts.get(c["id"]), retries.get(c["id"]))
                    for c in cases]
        for o in outcomes:
            if o.result == "regression":
                regressions.append(f"{instrument} {o.case}: {o.detail}")
            elif o.result == "infrastructure":
                infra.append(f"{instrument} {o.case}: {o.detail}")
        sections.append(subset_table(instrument, outcomes))
    return Verdict("subset", not regressions and not infra, regressions, infra, sections)


def full_verdict(config: dict, records: list[dict], problems: list[str],
                 runner_exits: dict[str, int],
                 cases_of=instrument_cases) -> Verdict:
    regressions, infra, sections = [], list(problems), []
    infra += [f"runner {name} exited {code}" for name, code in runner_exits.items() if code]
    repeats = config["full"]["repeats"]
    for instrument, minimum in config["full"]["min_passed"].items():
        mine = [r for r in records if r.get("instrument") == instrument
                and r.get("label") != RETRY]
        seen = {(r.get("case"), r.get("repeat")) for r in mine}
        expected = [(c, k) for c in cases_of(instrument) for k in range(repeats)]
        missing = [f"{c} r{k}" for c, k in expected if (c, k) not in seen]
        passed = sum(1 for r in mine if r.get("passed"))
        unjudged = [r for r in mine if infra_reason(r)]
        if missing:
            infra.append(f"{instrument}: incomplete run, {len(missing)}/{len(expected)} answers "
                         f"missing (--max-usd cut the run, or the runner stopped): "
                         f"{', '.join(missing[:10])}{' ...' if len(missing) > 10 else ''}")
        infra += [f"{instrument} {r.get('case')} r{r.get('repeat')}: {infra_reason(r)}"
                  for r in unjudged]
        # a regression only if the threshold is missed even with every missing or unjudged
        # answer counted as a pass; otherwise the infrastructure failure alone decides
        if passed + len(missing) + len(unjudged) < minimum:
            regressions.append(f"{instrument}: {passed}/{len(expected)} passed, below the "
                               f"threshold of {minimum}/{len(expected)}")
        sections.append(full_table(instrument, mine, passed, minimum, len(expected)))
    return Verdict("full", not regressions and not infra, regressions, infra, sections)


def _cost(records: list[dict]) -> str:
    solver = sum(r.get("solver_usd", 0.0) for r in records)
    judge = sum(r.get("judge_usd", 0.0) for r in records)
    return (f"Cost: solver US$ {solver:.4f}, grader US$ {judge:.4f}, total "
            f"US$ {solver + judge:.4f} ({len(records)} answers, retries included).")


def _cell(text: str, limit: int = 120) -> str:
    text = " ".join(str(text).split()).replace("|", "\\|")
    return text if len(text) <= limit else text[:limit - 1] + "…"


def subset_table(instrument: str, outcomes: list[Outcome]) -> str:
    green = sum(o.green for o in outcomes)
    on_retry = sum(o.result == "passed on retry" for o in outcomes)
    lines = [f"## {instrument}: {green}/{len(outcomes)} cases green"
             + (f" ({on_retry} passed on retry)" if on_retry else ""), "",
             "| case | result | status | seconds | detail |", "|---|---|---|---|---|"]
    for o in outcomes:
        last = o.records[-1] if o.records else {}
        lines.append(f"| {o.case} | {o.result} | {last.get('status', '-')} | "
                     f"{last.get('seconds', '-')} | {_cell(o.detail)} |")
    records = [r for o in outcomes for r in o.records]
    return "\n".join([*lines, "", _cost(records)])


def full_table(instrument: str, records: list[dict], passed: int, minimum: int,
               expected: int) -> str:
    by_case: dict[str, list[dict]] = {}
    for r in records:
        by_case.setdefault(r.get("case"), []).append(r)
    state = "green" if passed >= minimum else "red"
    lines = [(f"## {instrument}: {passed}/{expected} passed, green at {minimum}/{expected} or "
             f"more: {state}"), "", "| case | passed | failures |", "|---|---|---|"]
    for case, rs in sorted(by_case.items()):
        fails = ", ".join(f"r{r.get('repeat')}: {r.get('error_type')}" for r in rs
                          if not r.get("passed"))
        lines.append(f"| {case} | {sum(bool(r.get('passed')) for r in rs)}/{len(rs)} | "
                     f"{fails} |")
    return "\n".join([*lines, "", _cost(records)])


def summary(v: Verdict, config: dict) -> str:
    b = config["baseline"]
    rule = ("each case passes, or fails and then passes one retry" if v.suite == "subset"
            else "each instrument at or above its threshold, every answer recorded")
    lines = [f"# Evals gate ({v.suite}): {'green' if v.green else 'red'}", "",
             (f"Baseline: agent {b['agent_commit']}, {b['date']} "
             f"(agent_evals/gate_cases.yaml). Rule: {rule}."), ""]
    if v.regressions:
        lines += ["**Regressions** (the grader or the tool check failed the answer):", ""]
        lines += [f"- {_cell(x, 300)}" for x in v.regressions] + [""]
    if v.infrastructure:
        lines += ["**Infrastructure failures** (no verdict could be reached):", ""]
        lines += [f"- {_cell(x, 300)}" for x in v.infrastructure] + [""]
    lines += [("Every failure is read by hand before any label is counted; the gate only "
              "decides green or red."), ""]
    return "\n".join(lines + ["\n\n".join(v.sections)]) + "\n"


def runner_args(config: dict, suite: str, instrument: str) -> list[str]:
    if suite == "subset":
        s = config["subset"]
        ids = [c["id"] for c in s["cases"][instrument]]
        return ["--instrument", instrument, "--cases", *ids, "-r", str(s["repeats"]),
                "--max-usd", f"{s['max_usd']:.2f}", "--label", "subset"]
    f = config["full"]
    return ["--instrument", instrument, "-r", str(f["repeats"]),
            "--max-usd", f"{f['max_usd'][instrument]:.2f}", "--label", "full"]


def retry_args(config: dict, records: list[dict], instrument: str) -> list[str]:
    """Runner arguments to retry the subset cases whose first answer failed; [] if none.
    Missing cases are not retried: a cut run is an infrastructure failure."""
    firsts = _by_case(records, instrument, retry=False)
    ids = [c["id"] for c in config["subset"]["cases"][instrument]
           if c["id"] in firsts and not firsts[c["id"]].get("passed")]
    if not ids:
        return []
    return ["--instrument", instrument, "--cases", *ids, "-r", "1",
            "--max-usd", f"{config['subset']['retry_max_usd']:.2f}", "--label", RETRY]


def _exits(pairs: list[str]) -> dict[str, int]:
    out = {}
    for p in pairs:
        name, _, code = p.partition("=")
        try:
            out[name] = int(code)
        except ValueError:
            out[name] = 1  # an unreadable exit code is not a success
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    a = sub.add_parser("args", help="runner arguments for one instrument")
    a.add_argument("--suite", choices=("subset", "full"), required=True)
    a.add_argument("--instrument", required=True)
    r = sub.add_parser("retry-args", help="runner arguments for the retries; empty if none")
    r.add_argument("--instrument", required=True)
    r.add_argument("files", nargs="*", type=Path)
    c = sub.add_parser("check", help="apply the rule, write the summary, exit 0 or 1")
    c.add_argument("--suite", choices=("subset", "full"), required=True)
    c.add_argument("--runner-exit", action="append", default=[], metavar="NAME=CODE")
    c.add_argument("--summary", type=Path, help="also append the markdown here")
    c.add_argument("files", nargs="*", type=Path)
    args = parser.parse_args(argv)
    config = load_config()

    if args.command == "args":
        print(" ".join(runner_args(config, args.suite, args.instrument)))
        return 0
    records, problems = load_records(args.files)
    if args.command == "retry-args":
        print(" ".join(retry_args(config, records, args.instrument)))
        return 0
    judge = subset_verdict if args.suite == "subset" else full_verdict
    verdict = judge(config, records, problems, _exits(args.runner_exit))
    text = summary(verdict, config)
    sys.stdout.write(text)  # the job log
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as f:
            f.write(text)
    return 0 if verdict.green else 1


if __name__ == "__main__":
    sys.exit(main())
