#!/usr/bin/env python3
"""Combines runs of `latency/run.py` into one JSON file: per workload and latency, the time of every call of each
variant per run, each run's medians and speed-up, and those of all runs together.

    python3 latency/export.py results/latency/repeat-1 results/latency/repeat-2 -o latency.json
"""

import argparse
import json
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bench import stats  # noqa: E402

VARIANTS = ("baseline", "transformed")


def load(directory: Path) -> tuple[dict, dict]:
    """The settings of a run and its time per call in ms, by workload, latency and variant."""
    meta = json.loads((directory / "results.json").read_text())
    times: dict = {}
    for line in (directory / "runs.jsonl").read_text().splitlines():
        run = json.loads(line)
        key = (run["workload"], run["latency_ms"])
        cell = times.setdefault(key, {variant: [] for variant in VARIANTS} | {"peak": {v: 0 for v in VARIANTS}})
        cell[run["variant"]] += [d / run["repetitions"] * 1000 for d in run["durations_s"]]
        cell["peak"][run["variant"]] = max(cell["peak"][run["variant"]], run["peak_in_flight"])

    expected = {(r["workload"], r["latency_ms"]): r["expected_speedup"] for r in meta["results"]}
    return meta, {"times": times, "expected": expected}


def summary(baseline: list[float], transformed: list[float]) -> dict:
    compare = stats.compare(baseline, transformed, iterations=0)
    median_b, median_t = statistics.median(baseline), statistics.median(transformed)

    return {
        "baseline_median_ms": median_b,
        "transformed_median_ms": median_t,
        "saved_ms": median_b - median_t,
        "speedup": median_b / median_t if median_t else None,
        "mann_whitney_p": compare["mann_whitney_p"] if compare else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("runs", nargs="+", type=Path, help="results directories of latency/run.py")
    parser.add_argument("-o", "--output", type=Path, default=ROOT / "latency.json")
    args = parser.parse_args()

    loaded = [load(directory) for directory in args.runs]
    # In the order of `results.json`, by workload and latency, rather than the random order of the runs
    keys = list(loaded[0][1]["expected"])

    cells = []
    for workload, latency in keys:
        per_run = []
        for (meta, data), directory in zip(loaded, args.runs):
            cell = data["times"][(workload, latency)]
            per_run.append({
                "run": directory.name,
                **summary(cell["baseline"], cell["transformed"]),
                "peak_in_flight": cell["peak"],
                "baseline_ms": cell["baseline"],
                "transformed_ms": cell["transformed"],
            })

        pooled = {variant: [t for run in per_run for t in run[f"{variant}_ms"]] for variant in VARIANTS}
        speedups = [run["speedup"] for run in per_run if run["speedup"]]
        cells.append({
            "workload": workload,
            "latency_ms": latency,
            "expected_speedup": loaded[0][1]["expected"][(workload, latency)],
            "all_runs": {
                **summary(pooled["baseline"], pooled["transformed"]),
                "speedup_min": min(speedups),
                "speedup_max": max(speedups),
                "calls_per_variant": len(pooled["baseline"]),
            },
            "runs": per_run,
        })

    output = {
        "description": "Time per call of each workload of latency/workloads, before (baseline) and after "
                       "(transformed) swift-async fix --overlap-awaited-calls, against the delay server at each "
                       "latency. Times in ms; a speed-up is the median baseline over the median transformed time.",
        "runs": [
            {
                "run": directory.name,
                "started": meta["started"],
                "tool_commit": meta["tool"]["commit"],
                "tool_dirty": meta["tool"]["dirty"],
                "rounds": meta["rounds"],
                "iterations": meta["iterations"],
                "warmup": meta["warmup"],
            }
            for (meta, _), directory in zip(loaded, args.runs)
        ],
        "results": cells,
    }
    args.output.write_text(json.dumps(output, indent=2) + "\n")
    print(f"Wrote {args.output}: {len(cells)} workload × latency results of {len(loaded)} runs")


if __name__ == "__main__":
    main()
