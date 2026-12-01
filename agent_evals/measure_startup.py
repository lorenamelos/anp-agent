"""Server start time (the future cold start) and anp-mcp tool time, without any LLM call.

Each repetition runs in a new Python process and times, separately:
  (a) `import anp_agent.graph`;
  (b) `AnpToolbox.start(settings)` until it yields: anp-mcp subprocess, MCP initialize,
      list_tools, dataset read and the warm-up call.
With `--replay`, the same process then replays the anp-mcp calls recorded in eval result
files (calculator calls excluded: they run in-process), one at a time as the agent does,
and times each.

    uv run python -m agent_evals.measure_startup -n 5
    uv run python -m agent_evals.measure_startup -n 5 --replay agent_evals/results/<run>.jsonl

Needs no API key; needs the dataset in the Hugging Face cache (any first run downloads it,
so run once before measuring). Set HF_HUB_OFFLINE=1 to skip the Hub's revision checks.
"""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent


def child(replay: list[str]) -> None:
    """One measurement, in a fresh process; prints one JSON line."""
    t0 = time.perf_counter()
    import anp_agent.graph  # noqa: F401 - the import is what is timed
    import_s = time.perf_counter() - t0

    from agent_evals.latency_report import load
    from anp_agent.config import Settings
    from anp_agent.mcp_client import AnpToolbox

    calls = [c for p in replay for r in load(Path(p)) for c in r["calls"]
             if c["name"] != "calculate"]

    async def run():
        t1 = time.perf_counter()
        async with AnpToolbox.start(Settings.from_env()) as toolbox:
            start_s = time.perf_counter() - t1
            timed = []
            for c in calls:
                record = await toolbox.call(c["name"], c["args"])
                timed.append({"name": c["name"], "seconds": record["seconds"],
                              "status": record["status"]})
        return start_s, timed

    start_s, timed = asyncio.run(run())
    print(json.dumps({"import_s": import_s, "start_s": start_s, "calls": timed}))


def dataset_size() -> tuple[str, int]:
    """Bytes of the dataset files at the pinned revision, in the Hugging Face cache."""
    from anp_mcp import server
    from huggingface_hub import constants

    repo = Path(constants.HF_HUB_CACHE) / ("datasets--" + server.DATASET_REPO.replace("/", "--"))
    commit = (repo / "refs" / server.DATASET_REVISION).read_text().strip()
    snapshot = repo / "snapshots" / commit
    size = sum(f.stat().st_size for f in snapshot.iterdir())  # stat follows the blob links
    return f"{server.DATASET_REPO}@{server.DATASET_REVISION} ({commit[:7]})", size


def stats(values: list[float]) -> str:
    a = np.asarray(values)
    return (f"{np.median(a):.2f} | {a.min():.2f} | {a.max():.2f} | "
            + ", ".join(f"{v:.2f}" for v in values))


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-n", type=int, default=5, help="repetitions, one process each")
    parser.add_argument("--replay", nargs="*", default=[], help="result files to replay")
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.child:
        return child(args.replay)

    runs = []
    for _ in range(args.n):
        wall = time.perf_counter()
        out = subprocess.run([sys.executable, "-m", "agent_evals.measure_startup", "--child",
                              "--replay", *args.replay], cwd=ROOT, check=True,
                             capture_output=True, text=True).stdout
        runs.append({**json.loads(out.strip().splitlines()[-1]),
                     "process_s": time.perf_counter() - wall})
        runs[-1]["calls"] = runs[-1]["calls"] if args.replay else []

    name, size = dataset_size()
    offline = os.environ.get("HF_HUB_OFFLINE", "") not in ("", "0")
    print(f"# Server start, {args.n} new processes (HF_HUB_OFFLINE={'1' if offline else 'unset'})"
          "\n")
    print("| Step | median s | min s | max s | runs (s) |\n|---|---|---|---|---|")
    print(f"| (a) import anp_agent.graph | {stats([r['import_s'] for r in runs])} |")
    print(f"| (b) AnpToolbox.start to warm-up done | {stats([r['start_s'] for r in runs])} |")
    print(f"| whole child process (interpreter, a, b, replay, exit) | "
          f"{stats([r['process_s'] for r in runs])} |")
    print(f"\nDataset in the HF cache: {name}, {size:,} bytes ({size / 2**20:.2f} MiB).")
    if not args.replay:
        return
    by_name: dict[str, list[float]] = {}
    for r in runs:
        for c in r["calls"]:
            by_name.setdefault(c["name"], []).append(c["seconds"])
    bad = sum(c["status"] != "ok" for r in runs for c in r["calls"])
    n_calls = len(runs[0]["calls"])
    print(f"\n# Tool calls replayed: {n_calls} anp-mcp calls from {len(args.replay)} file(s), "
          f"x {args.n} processes; {bad} not ok\n")
    print("| tool | n | p50 s | p95 s | max s |\n|---|---|---|---|---|")
    for k, v in sorted(by_name.items()):
        a = np.asarray(v)
        print(f"| {k} | {a.size} | {np.percentile(a, 50, method='linear'):.3f} | "
              f"{np.percentile(a, 95, method='linear'):.3f} | {a.max():.3f} |")
    totals = [sum(c["seconds"] for c in r["calls"]) for r in runs]
    print(f"\nSum of all replayed calls per process: {stats(totals)} s (median | min | max | runs)")


if __name__ == "__main__":
    main()
