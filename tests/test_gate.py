import json
from collections import defaultdict

import pytest

from agent_evals.gate import (
    BASELINES,
    case_outcome,
    full_verdict,
    load_config,
    load_records,
    main,
    min_passed,
    retry_args,
    runner_args,
    subset_verdict,
    summary,
)

CONFIG = load_config()


def rec(case, passed=True, instrument="v3", label="subset", repeat=0, status="answered",
        error_type=None, reason="ok", **extra):
    return {"instrument": instrument, "case": case, "repeat": repeat, "label": label,
            "passed": passed, "status": status, "error": None, "tool_ok": True,
            "error_type": error_type or ("none" if passed else "wrong_number"),
            "reason": reason, "solver_usd": 0.001, "judge_usd": 0.01, "seconds": 5.0, **extra}


def subset_records(**override):
    """One passing first answer per subset case; override[case] replaces it (None drops it)."""
    out = []
    for instrument, cases in CONFIG["subset"]["cases"].items():
        for c in cases:
            r = override.get(c["id"], rec(c["id"], instrument=instrument))
            if r is not None:
                out.append(r)
    return out


# The configuration can be checked against the committed baseline files.

def baseline(instrument):
    return load_records([BASELINES / CONFIG["baseline"]["runs"][instrument]["file"]])


@pytest.mark.parametrize("instrument", ["v3", "agent-v1"])
def test_baseline_counts_match_the_files(instrument):
    records, problems = baseline(instrument)
    run = CONFIG["baseline"]["runs"][instrument]
    assert not problems
    assert (sum(r["passed"] for r in records), len(records)) == (run["passed"], run["answers"])
    assert {r["agent_commit"] for r in records} == {CONFIG["baseline"]["agent_commit"]}
    assert {r["instrument"] for r in records} == {instrument}


@pytest.mark.parametrize("instrument", ["v3", "agent-v1"])
def test_subset_cases_passed_3_of_3_in_the_baseline(instrument):
    records, _ = baseline(instrument)
    passes = defaultdict(list)
    for r in records:
        passes[r["case"]].append(r["passed"])
    for c in CONFIG["subset"]["cases"][instrument]:
        assert passes[c["id"]] == [True, True, True], c["id"]
        assert c["reason"]


@pytest.mark.parametrize("instrument", ["v3", "agent-v1"])
def test_thresholds_follow_the_binomial_rule(instrument):
    run = CONFIG["baseline"]["runs"][instrument]
    assert CONFIG["full"]["min_passed"][instrument] == min_passed(
        run["answers"], run["passed"], CONFIG["full"]["false_alarm"])


def test_min_passed():
    assert min_passed(63, 62, 0.05) == 60  # P(<= 59) = 1.8%, P(<= 60) = 7.9%
    assert min_passed(42, 35, 0.05) == 31  # P(<= 30) = 3.8%, P(<= 31) = 7.9%
    assert min_passed(10, 10, 0.05) == 10  # a perfect baseline: any failure is red


# The subset rule.

def test_subset_all_pass_is_green():
    v = subset_verdict(CONFIG, subset_records(), [], {"v3": 0, "agent-v1": 0})
    assert v.green and not v.regressions and not v.infrastructure


def test_failure_without_retry_is_a_regression():
    v = subset_verdict(CONFIG, subset_records(q05=rec("q05", passed=False)), [], {})
    assert not v.green and not v.infrastructure
    assert v.regressions[0].startswith("v3 q05: wrong_number")


def test_a_retry_that_passes_saves_the_case():
    records = subset_records(a07=rec("a07", False, "agent-v1")) + [
        rec("a07", True, "agent-v1", label="retry")]
    v = subset_verdict(CONFIG, records, [], {})
    assert v.green
    assert "| a07 | passed on retry |" in summary(v, CONFIG)


def test_a_retry_that_fails_is_red():
    records = subset_records(q11=rec("q11", False)) + [
        rec("q11", False, label="retry", error_type="incomplete", reason="no average")]
    v = subset_verdict(CONFIG, records, [], {})
    assert not v.green
    assert v.regressions == ["v3 q11: failed twice; retry: incomplete: no average"]


def test_infrastructure_is_reported_apart_from_regressions():
    timeout = rec("q01", False, status="error", error="question timed out after 120 s")
    no_verdict = rec("a12", False, "agent-v1", reason="GRADER DID NOT CALL grade: ...")
    v = subset_verdict(CONFIG, subset_records(q01=timeout, a12=no_verdict, q17=None), [],
                       {"agent-v1": 2})
    assert not v.green and not v.regressions
    text = "\n".join(v.infrastructure)
    assert "runner agent-v1 exited 2" in text
    assert "v3 q01: status error: question timed out" in text
    assert "agent-v1 a12: the grader gave no verdict" in text
    assert "v3 q17: missing" in text
    out = summary(v, CONFIG)
    assert "**Infrastructure failures**" in out and "**Regressions**" not in out


def test_tool_check_failure_is_a_regression():
    o = case_outcome("v3", "q01", rec("q01", False, tool_ok=False, error_type="none"), None)
    assert o.result == "regression" and "tool check" in o.detail


def test_retries_and_runner_arguments():
    records = subset_records(q05=rec("q05", False), q08=None)
    assert retry_args(CONFIG, records, "v3") == [
        "--instrument", "v3", "--cases", "q05", "-r", "1", "--max-usd", "0.05", "--label",
        "retry"]  # q08 is missing, not failed: no retry
    assert retry_args(CONFIG, subset_records(), "agent-v1") == []
    assert runner_args(CONFIG, "subset", "agent-v1")[:3] == ["--instrument", "agent-v1",
                                                             "--cases"]
    assert runner_args(CONFIG, "full", "v3") == ["--instrument", "v3", "-r", "3",
                                                 "--max-usd", "1.00", "--label", "full"]


# The full suite.

def full_records(instrument, cases, fails):
    return [rec(c, passed=i >= fails or k > 0, instrument=instrument, label="full", repeat=k)
            for i, c in enumerate(cases) for k in range(3)]


V3 = [f"q{i:02}" for i in range(1, 22)]
A1 = [f"a{i:02}" for i in range(1, 15)]


def cases_of(instrument):
    return V3 if instrument == "v3" else A1


@pytest.mark.parametrize(("v3_fails", "green"), [(3, True), (4, False)])
def test_full_suite_threshold(v3_fails, green):
    records = full_records("v3", V3, v3_fails) + full_records("agent-v1", A1, 0)
    v = full_verdict(CONFIG, records, [], {}, cases_of=cases_of)
    assert v.green is green  # 60/63 is green, 59/63 is red
    if not green:
        assert v.regressions == ["v3: 59/63 passed, below the threshold of 60/63"]
        assert not v.infrastructure


def test_full_suite_with_missing_answers_is_infrastructure():
    records = full_records("v3", V3, 0)[:-2] + full_records("agent-v1", A1, 0)
    v = full_verdict(CONFIG, records, [], {}, cases_of=cases_of)
    assert not v.green and not v.regressions
    assert v.infrastructure == [("v3: incomplete run, 2/63 answers missing (--max-usd cut the "
                                 "run, or the runner stopped): q21 r1, q21 r2")]


def test_full_suite_missing_answers_that_cannot_save_it_is_also_a_regression():
    records = full_records("v3", V3, 6)[:-1] + full_records("agent-v1", A1, 0)
    v = full_verdict(CONFIG, records, [], {}, cases_of=cases_of)
    # 56 passed and 1 missing: below 60 even if the missing answer had passed
    assert v.regressions == ["v3: 56/63 passed, below the threshold of 60/63"]
    assert v.infrastructure[0].startswith("v3: incomplete run, 1/63 answers missing")


# Files.

def test_empty_and_broken_files(tmp_path):
    empty, broken = tmp_path / "empty.jsonl", tmp_path / "broken.jsonl"
    empty.write_text("")
    broken.write_text(json.dumps(rec("q01")) + "\n{not json\n")
    records, problems = load_records([empty, broken, tmp_path / "absent.jsonl"])
    assert len(records) == 1
    assert problems[0] == "broken.jsonl line 2: not valid JSON"
    assert problems[1].startswith("cannot read absent.jsonl")
    v = subset_verdict(CONFIG, records, problems, {})
    assert not v.green and "broken.jsonl line 2: not valid JSON" in v.infrastructure


def test_main_exit_codes_and_summary(tmp_path, capsys):
    good = tmp_path / "good.jsonl"
    good.write_text("".join(json.dumps(r) + "\n" for r in subset_records()))
    out = tmp_path / "summary.md"
    assert main(["check", "--suite", "subset", "--runner-exit", "v3=0", "--summary", str(out),
                 str(good)]) == 0
    assert out.read_text().startswith("# Evals gate (subset): green")
    assert main(["check", "--suite", "subset", str(tmp_path / "empty.jsonl")]) == 1
    assert "Evals gate (subset): red" in capsys.readouterr().out
    assert main(["check", "--suite", "subset", "--runner-exit", "v3=x", str(good)]) == 1


@pytest.mark.parametrize("suite", ["subset", "full"])
def test_check_without_any_result_file_is_an_incomplete_run(suite, tmp_path, monkeypatch):
    monkeypatch.setattr("agent_evals.gate.instrument_cases", cases_of)
    out = tmp_path / "summary.md"
    assert main(["check", "--suite", suite, "--summary", str(out)]) == 1
    text = out.read_text()
    assert text.startswith(f"# Evals gate ({suite}): red")
    assert "**Infrastructure failures**" in text and "incomplete run" in text
    assert "**Regressions**" not in text
