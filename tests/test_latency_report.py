import json

import numpy as np
import pytest

from agent_evals.latency_report import (
    bootstrap_ci,
    bootstrap_ci_by_case,
    by_value,
    distribution,
    is_timeout,
    main,
    over,
    percentiles,
    slowest,
    statuses,
    tools_called,
)


def row(seconds, llm_calls=2, status="answered", error=None, case="q01", repeat=0, calls=()):
    return {"seconds": seconds, "llm_calls": llm_calls, "tool_calls_used": 1,
            "calculator_calls_used": 0, "status": status, "error": error, "case": case,
            "repeat": repeat, "calls": [{"name": n} for n in calls], "regenerated": False,
            "budget_reached": status == "budget_reached", "instrument": "v3",
            "agent_commit": "abc1234"}


def test_percentiles_are_numpy_linear():
    p = percentiles([1, 2, 3, 4, 10])
    assert p == {"p50": 3.0, "p90": pytest.approx(7.6), "p95": pytest.approx(8.8), "max": 10.0}


def test_bootstrap_ci_is_seeded_and_brackets_the_estimate():
    s = list(np.random.default_rng(1).gamma(2, 3, size=60))
    lo, hi = bootstrap_ci(s, n=2000)
    assert (lo, hi) == bootstrap_ci(s, n=2000)
    assert lo <= percentiles(s)["p95"] <= hi <= max(s)
    assert bootstrap_ci([5.0] * 10, n=200) == (5.0, 5.0)


def test_bootstrap_by_case_keeps_repeats_together():
    # two cases, three repeats each: any resample is a multiset of whole cases, so the p95
    # can only come from {1,1,1,...} or {9,9,9,...} or a mix of the two blocks
    rows = [row(1, case="a", repeat=i) for i in range(3)] + \
           [row(9, case="b", repeat=i) for i in range(3)]
    lo, hi = bootstrap_ci_by_case(rows, n=2000)
    assert (lo, hi) == bootstrap_ci_by_case(rows, n=2000) == (1.0, 9.0)
    # same case id under two instruments is two cases
    other = [{**r, "instrument": "agent-v1"} for r in rows[:3]]
    assert bootstrap_ci_by_case(rows[:3] + other, n=200) == (1.0, 1.0)


def test_by_case_is_wider_than_by_answer_when_repeats_correlate():
    rng = np.random.default_rng(2)
    rows = [row(float(base + rng.normal(0, 0.3)), case=f"c{k}", repeat=i)
            for k, base in enumerate(rng.gamma(2, 3, size=20)) for i in range(3)]
    clo, chi = bootstrap_ci_by_case(rows, n=2000)
    alo, ahi = bootstrap_ci([r["seconds"] for r in rows], n=2000)
    assert chi - clo > ahi - alo


def test_over_is_strict():
    assert over([19.9, 20.0, 20.1, 29.0, 30], (20, 29)) == {20: 3, 29: 1}


def test_distributions_and_groups():
    rows = [row(2, 1), row(4, 2), row(6, 2), row(9, 3)]
    assert distribution(rows, "llm_calls") == {1: 1, 2: 2, 3: 1}
    assert by_value(rows) == {1: {"n": 1, "median": 2.0, "max": 2},
                              2: {"n": 2, "median": 5.0, "max": 6},
                              3: {"n": 1, "median": 9.0, "max": 9}}


def test_statuses_count_question_timeouts():
    rows = [row(3), row(120, status="error", error="question timed out after 120 s"),
            row(1, status="error", error="APIError: overloaded"), row(8, status="budget_reached")]
    assert is_timeout(rows[1]) and not is_timeout(rows[2])
    assert statuses(rows) == {"answered": 1, "budget_reached": 1, "error": 2,
                              "error: question timeout": 1}


def test_slowest_and_tools_called():
    rows = [row(s, repeat=i) for i, s in enumerate([3, 9, 1, 7])]
    assert [r["seconds"] for r in slowest(rows, 2)] == [9, 7]
    assert tools_called(row(1, calls=["a", "b", "a"])) == "a×2, b"
    assert tools_called(row(1)) == "none"


def test_main_prints_each_file_and_the_pool(tmp_path, capsys):
    paths = []
    for name, secs in (("a.jsonl", [1, 2, 3]), ("b.jsonl", [10, 21, 30])):
        p = tmp_path / name
        p.write_text("".join(json.dumps(row(s, case=f"{name}{k}")) + "\n"
                             for k, s in enumerate(secs)))
        paths.append(str(p))
    main([*paths, "--html", str(tmp_path / "ecdf.html")])
    out = capsys.readouterr().out
    assert "## a.jsonl" in out and "## b.jsonl" in out and "Pooled: 2 files, 6 answers" in out
    assert "| > 29 s | 1/6 (16.7%) |" in out
    assert (tmp_path / "ecdf.html").exists()
