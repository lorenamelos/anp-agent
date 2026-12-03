"""Latency per question from eval result files (offline: reads the JSONL, calls nothing).

`seconds` is the wall-clock time of one `answer()` call in run_agent_evals: the graph from
the question to the final text, LLM and tool calls included, the grader excluded, the server
already started. Percentiles use numpy's "linear" method. The 95% interval of the p95 is a
percentile bootstrap with a fixed seed, shown two ways: resampling cases, with a case's
repeats kept together (the one to read: repeats of a case are not independent), and
resampling answers (narrower, for comparison).

    uv run python -m agent_evals.latency_report agent_evals/results/<run>.jsonl [...]

Prints markdown to stdout and writes an ECDF of `seconds` (Plotly, HTML) next to the results.
Latency is not accuracy: files of different instruments from the same agent commit may be
pooled here, and each file is also shown alone. Records with a `request_log` (request-log/v1,
from the agent after the request log was added) also get the time per stage: LLM, tools,
guardrail and the rest; older files simply lack that table.
"""

import argparse
import json
from collections import Counter
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "agent_evals" / "results"
METHOD = "linear"  # numpy.percentile method
QUANTILES = (50, 90, 95)
THRESHOLDS_S = (20, 25, 29)  # 29 s: API Gateway REST's default integration timeout
BOOT_N, BOOT_SEED, BOOT_LEVEL = 10_000, 0, 0.95
COUNTED = ("llm_calls", "tool_calls_used", "calculator_calls_used")
STAGES = ("total", "llm", "tools", "guardrail", "other")  # request-log/v1 latency_s


def load(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def percentiles(seconds: list[float]) -> dict[str, float]:
    a = np.asarray(seconds, dtype=float)
    out = {f"p{q}": float(np.percentile(a, q, method=METHOD)) for q in QUANTILES}
    return {**out, "max": float(a.max())}


def bootstrap_ci(seconds: list[float], q: float = 95, n: int = BOOT_N, seed: int = BOOT_SEED,
                 level: float = BOOT_LEVEL) -> tuple[float, float]:
    """Percentile bootstrap interval of the q-th percentile, resampling answers."""
    a = np.asarray(seconds, dtype=float)
    rng = np.random.default_rng(seed)
    samples = rng.choice(a, size=(n, a.size), replace=True)
    return _interval(np.percentile(samples, q, axis=1, method=METHOD), level)


def bootstrap_ci_by_case(rows: list[dict], q: float = 95, n: int = BOOT_N,
                         seed: int = BOOT_SEED, level: float = BOOT_LEVEL) -> tuple[float, float]:
    """Percentile bootstrap interval of the q-th percentile, resampling cases with
    replacement and taking all repeats of each drawn case together."""
    groups: dict[tuple, list[float]] = {}
    for r in rows:
        groups.setdefault((r.get("instrument"), r["case"]), []).append(r["seconds"])
    cases = [np.asarray(v, dtype=float) for v in groups.values()]
    rng = np.random.default_rng(seed)
    picks = rng.integers(0, len(cases), size=(n, len(cases)))
    stats = np.array([np.percentile(np.concatenate([cases[i] for i in pick]), q, method=METHOD)
                      for pick in picks])
    return _interval(stats, level)


def _interval(stats: np.ndarray, level: float) -> tuple[float, float]:
    tail = (1 - level) / 2 * 100
    lo, hi = np.percentile(stats, (tail, 100 - tail), method=METHOD)
    return float(lo), float(hi)


def over(seconds: list[float], thresholds=THRESHOLDS_S) -> dict[float, int]:
    """How many answers took strictly longer than each threshold."""
    return {t: sum(1 for s in seconds if s > t) for t in thresholds}


def distribution(rows: list[dict], key: str) -> dict[int, int]:
    return dict(sorted(Counter(r[key] for r in rows).items()))


def by_value(rows: list[dict], key: str = "llm_calls") -> dict[int, dict]:
    """n, median and max of `seconds` for each value of `key`."""
    groups: dict[int, list[float]] = {}
    for r in rows:
        groups.setdefault(r[key], []).append(r["seconds"])
    return {k: {"n": len(v), "median": float(np.median(v)), "max": max(v)}
            for k, v in sorted(groups.items())}


def is_timeout(row: dict) -> bool:
    """The question hit question_timeout_s (graph.answer's error text): status "error", or
    "budget_reached" with the emergency answer when tool results had come back."""
    return "timed out" in (row.get("error") or "")


def statuses(rows: list[dict]) -> dict[str, int]:
    counts = dict(sorted(Counter(r.get("status") for r in rows).items()))
    return {**counts, "question timeout (any status)": sum(map(is_timeout, rows))}


def tools_called(row: dict) -> str:
    names = Counter(c["name"] for c in row.get("calls", []))
    return ", ".join(f"{n}×{k}" if k > 1 else n for n, k in names.items()) or "none"


def stages(rows: list[dict]) -> tuple[int, dict[str, dict]] | None:
    """p50, p95, sum and share of the summed total, per stage, over the answers that carry
    a request_log; None if none does."""
    logged = [r["request_log"]["latency_s"] for r in rows
              if isinstance(r.get("request_log"), dict) and "latency_s" in r["request_log"]]
    if not logged:
        return None
    total = sum(x["total"] for x in logged)
    out = {}
    for k in STAGES:
        v = np.asarray([x[k] for x in logged], dtype=float)
        out[k] = {"p50": float(np.percentile(v, 50, method=METHOD)),
                  "p95": float(np.percentile(v, 95, method=METHOD)),
                  "sum": float(v.sum()), "share": float(v.sum() / total) if total else 0.0}
    return len(logged), out


def slowest(rows: list[dict], k: int = 5) -> list[dict]:
    return sorted(rows, key=lambda r: r["seconds"], reverse=True)[:k]


def _frac(count: int, n: int) -> str:
    return f"{count}/{n} ({count / n:.1%})"


def section(title: str, rows: list[dict]) -> str:
    s = [r["seconds"] for r in rows]
    n = len(s)
    p = percentiles(s)
    clo, chi = bootstrap_ci_by_case(rows)
    alo, ahi = bootstrap_ci(s)
    n_cases = len({(r.get("instrument"), r["case"]) for r in rows})
    lines = [f"## {title}", "",
             (f"n = {n} answers from {n_cases} cases. Percentiles: numpy, method={METHOD}. "
              f"p95 intervals: {BOOT_LEVEL:.0%} percentile bootstrap, {BOOT_N} resamples, "
              f"seed {BOOT_SEED}, resampling cases (repeats together) or answers."), "",
             ("| n | p50 (s) | p90 (s) | p95 (s) | p95 95% CI, by case (s) | "
              "p95 95% CI, by answer (s) | max (s) |"),
             "|---|---|---|---|---|---|---|",
             (f"| {n} | {p['p50']:.1f} | {p['p90']:.1f} | {p['p95']:.1f} | "
              f"{clo:.1f}–{chi:.1f} | {alo:.1f}–{ahi:.1f} | {p['max']:.1f} |"), "",
             "| Over | Answers |", "|---|---|"]
    lines += [f"| > {t} s | {_frac(c, n)} |" for t, c in over(s).items()]
    lines += ["", "| Status | Answers |", "|---|---|"]
    lines += [f"| {k} | {_frac(v, n)} |" for k, v in statuses(rows).items()]
    for key in COUNTED:
        lines += ["", f"| {key} | Answers |", "|---|---|"]
        lines += [f"| {k} | {_frac(v, n)} |" for k, v in distribution(rows, key).items()]
    lines += ["", "| llm_calls | n | median s | max s |", "|---|---|---|---|"]
    lines += [f"| {k} | {g['n']} | {g['median']:.1f} | {g['max']:.1f} |"
              for k, g in by_value(rows).items()]
    lines += ["", "Slowest 5:", "",
              ("| case | repeat | s | status | llm_calls | tools called | regenerated | "
               "budget_reached |"), "|---|---|---|---|---|---|---|---|"]
    lines += [f"| {r['case']} | {r['repeat']} | {r['seconds']:.1f} | {r['status']} | "
              f"{r['llm_calls']} | {tools_called(r)} | {r['regenerated']} | "
              f"{r['budget_reached']} |" for r in slowest(rows)]
    staged = stages(rows)
    if staged:
        k, by_stage = staged
        lines += ["", f"Seconds per stage (request_log, {_frac(k, n)} answers):", "",
                  "| stage | p50 (s) | p95 (s) | sum (s) | share of total |",
                  "|---|---|---|---|---|"]
        lines += [f"| {s} | {g['p50']:.3f} | {g['p95']:.3f} | {g['sum']:.1f} | {g['share']:.1%} |"
                  for s, g in by_stage.items()]
    return "\n".join(lines) + "\n"


def ecdf_html(groups: dict[str, list[float]], out: Path) -> None:
    import plotly.graph_objects as go

    colors = ("#2a78d6", "#eb6834", "#1baf7a")  # categorical slots 1-3, fixed order
    fig = go.Figure()
    for (label, s), color in zip(groups.items(), colors, strict=False):
        x = np.sort(np.asarray(s, dtype=float))
        y = np.arange(1, x.size + 1) / x.size
        fig.add_trace(go.Scatter(x=x, y=y, mode="lines", line={"shape": "hv", "width": 2,
                                 "color": color}, name=f"{label} (n={x.size})",
                                 hovertemplate="%{x:.1f} s: %{y:.0%} of answers<extra></extra>"))
    for t, text in ((20, "20 s"), (29, "29 s: API Gateway REST default")):
        fig.add_vline(x=t, line={"color": "#8a8985", "width": 1, "dash": "dash"},
                      annotation_text=text, annotation_position="bottom right")
    fig.update_layout(title="Seconds per answer (ECDF)", xaxis_title="seconds per answer",
                      yaxis_title="share of answers at or below", yaxis_tickformat=".0%",
                      template="plotly_white", hovermode="closest",
                      legend={"orientation": "h", "y": -0.2})
    fig.write_html(out, include_plotlyjs="cdn")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--html", type=Path, default=OUT / "latency_ecdf.html")
    args = parser.parse_args(argv)
    runs = {p: load(p) for p in args.files}
    print("# Latency per answer\n")
    for p, rows in runs.items():
        instruments = sorted({r.get("instrument") for r in rows})
        commits = sorted({r.get("agent_commit") for r in rows})
        print(section(f"{p.name} (instrument {', '.join(instruments)}, agent "
                      f"{', '.join(commits)})", rows))
    if len(runs) > 1:
        pooled = [r for rows in runs.values() for r in rows]
        print(section(f"Pooled: {len(runs)} files, {len(pooled)} answers (latency only, "
                      f"not accuracy)", pooled))
    groups = {", ".join(sorted({r.get("instrument") for r in rows})): [r["seconds"] for r in rows]
              for rows in runs.values()}
    ecdf_html(groups, args.html)
    print(f"ECDF: {args.html.relative_to(ROOT) if args.html.is_relative_to(ROOT) else args.html}")


if __name__ == "__main__":
    main()
