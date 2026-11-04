#!/usr/bin/env python3
"""Times the workloads of `latency/workloads` before and after swift-async, against the delay server, at a range of
latencies, where a test suite with mocked I/O shows none of what overlapping requests saves.

    python3 latency/run.py                                   # results/latency/<timestamp>/
    python3 latency/run.py --latencies 0,10,50 --rounds 3

The transformed copy is rewritten with `fix --skip-tests --overlap-awaited-calls`. Each round runs every workload,
latency and variant once, in a random order, so drift of the machine spreads over both variants. The delay server
counts the requests in flight at once, which tells whether a variant overlaps them at all.
"""

import argparse
import datetime
import json
import random
import shutil
import statistics
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bench import env, fail, log, stats, workspace  # noqa: E402
from bench.runner import output, timed  # noqa: E402

SOURCE = ROOT / "latency" / "workloads"
WORK = workspace.WORK / "latency"
PRODUCT = "LatencyBench"

# The latencies one after the other of each workload, before and after, which is what it takes at a high latency.
# `cached` waits for nothing, so it only shows the cost of the child tasks
EXPECTED = {
    "dashboard": (3, 1),
    "profile": (3, 2),
    "chain": (2, 2),
    "cached": (0, 0),
}
VARIANTS = ("baseline", "transformed")


def prepare(variant: str, tool: str) -> str:
    """A copy of the workloads as a git repository, its `.build` kept, rewritten for `transformed`. Gives the diff."""
    directory = WORK / variant
    directory.mkdir(parents=True, exist_ok=True)

    for entry in directory.iterdir():
        if entry.name != ".build":
            shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
    shutil.copytree(SOURCE, directory, ignore=shutil.ignore_patterns(".build"), dirs_exist_ok=True)
    # The `.build` of an earlier run stays, but isn't part of the diff
    (directory / ".gitignore").write_text(".build/\n")

    output(["git", "init", "--quiet"], cwd=directory)
    output(["git", "add", "-A"], cwd=directory)
    output(["git", "-c", "user.name=bench", "-c", "user.email=bench@localhost", "commit", "--quiet", "-m", "workloads"],
           cwd=directory)

    if variant == "transformed":
        log_path = WORK / "transform.log"
        timing = timed([tool, "fix", "--skip-tests", "--overlap-awaited-calls", str(directory)], log=log_path)
        if not timing.ok:
            fail(f"transforming the workloads failed, see {log_path}")

    return workspace.diff(directory)


def build(variant: str) -> Path:
    directory = WORK / variant
    log_path = WORK / f"build-{variant}.log"
    if not timed(["swift", "build", "-c", "release", "--product", PRODUCT], cwd=directory, log=log_path).ok:
        fail(f"building {variant} failed, see {log_path}")

    return Path(output(["swift", "build", "-c", "release", "--show-bin-path"], cwd=directory)) / PRODUCT


def server_get(port: int, path: str) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/{path}", timeout=10) as response:
        return json.load(response)


def start_server(port: int) -> subprocess.Popen:
    server = subprocess.Popen([sys.executable, str(ROOT / "latency" / "delay_server.py"), "--port", str(port)],
                              stdout=subprocess.DEVNULL)
    for _ in range(50):
        try:
            server_get(port, "stats")
            return server
        except OSError:
            time.sleep(0.1)

    server.kill()
    fail(f"the delay server didn't start on port {port}")


def run_once(binary: Path, workload: str, latency: int, args) -> dict:
    server_get(args.port, "reset")
    result = subprocess.run([str(binary), workload, str(latency), str(args.iterations), str(args.warmup), str(args.port)],
                            capture_output=True, text=True, timeout=600)
    if result.returncode != 0:
        fail(f"{binary} {workload} {latency} failed ({result.returncode}): {result.stderr.strip()}")

    measured = json.loads(result.stdout)
    served = server_get(args.port, "stats")
    return {**measured, "peak_in_flight": served["peak"], "requests": served["requests"]}


def summarize(samples: dict, args) -> list[dict]:
    rows = []
    for workload in args.workloads:
        for latency in args.latencies:
            runs = {variant: samples[(workload, latency, variant)] for variant in VARIANTS}
            # Seconds per call of the workload, a `cached` iteration repeats it
            durations = {
                variant: [d / run["repetitions"] for run in runs[variant] for d in run["durations_s"]]
                for variant in VARIANTS
            }
            medians = {variant: statistics.median(durations[variant]) for variant in VARIANTS}
            sequential, overlapped = EXPECTED[workload]

            rows.append({
                "workload": workload,
                "latency_ms": latency,
                "baseline": stats.describe(durations["baseline"]),
                "transformed": stats.describe(durations["transformed"]),
                "compare": stats.compare(durations["baseline"], durations["transformed"]),
                "speedup": medians["baseline"] / medians["transformed"] if medians["transformed"] else None,
                "saved_ms": (medians["baseline"] - medians["transformed"]) * 1000,
                "expected_saved_ms": (sequential - overlapped) * latency,
                "expected_speedup": sequential / overlapped if overlapped else None,
                "peak_in_flight": {variant: max(run["peak_in_flight"] for run in runs[variant]) for variant in VARIANTS},
            })

    return rows


def write_summary(path: Path, rows: list[dict], meta: dict) -> None:
    lines = [
        "# Latency benchmark",
        "",
        f"{meta['started']}, tool {meta['tool']['commit'][:7] if meta['tool']['commit'] else '?'}"
        f"{' (dirty)' if meta['tool']['dirty'] else ''}, {meta['rounds']} rounds × {meta['iterations']} iterations "
        f"(+{meta['warmup']} warm-up) per workload, latency and variant.",
        "",
        "Median time per call; *expected* is the latencies the transformation takes off at that latency, "
        "*peak* the requests the delay server had in flight at once (baseline → transformed).",
        "",
        "| workload | latency | baseline | transformed | saved | expected | speed-up | p | peak |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for row in rows:
        compare = row["compare"] or {}
        p = compare.get("mann_whitney_p")
        lines.append(
            f"| {row['workload']} | {row['latency_ms']} ms "
            f"| {row['baseline']['median'] * 1000:.3f} ms | {row['transformed']['median'] * 1000:.3f} ms "
            f"| {row['saved_ms']:.3f} ms | {row['expected_saved_ms']} ms "
            f"| {row['speedup']:.2f}× | {p:.2g} "
            f"| {row['peak_in_flight']['baseline']} → {row['peak_in_flight']['transformed']} |"
            if p is not None else
            f"| {row['workload']} | {row['latency_ms']} ms | | | | | | | |"
        )

    path.write_text("\n".join(lines) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--latencies", default="0,1,5,10,25,50,100",
                        type=lambda s: [int(x) for x in s.split(",")], help="ms per request, comma-separated")
    parser.add_argument("--workloads", default=",".join(EXPECTED), type=lambda s: s.split(","))
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--iterations", type=int, default=20, help="measured calls of a workload per run")
    parser.add_argument("--warmup", type=int, default=3)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--tool-source", type=Path, default=ROOT / "async-swift-source")
    parser.add_argument("--results", type=Path, help="default: results/latency/<timestamp>")
    args = parser.parse_args()

    unknown = set(args.workloads) - set(EXPECTED)
    if unknown:
        fail(f"unknown workloads {sorted(unknown)}, one of {list(EXPECTED)}")

    started = datetime.datetime.now()
    results = args.results or ROOT / "results" / "latency" / started.strftime("%Y%m%d-%H%M%S")
    results.mkdir(parents=True, exist_ok=True)
    WORK.mkdir(parents=True, exist_ok=True)

    tool = workspace.build_tool(args.tool_source, results / "tool-build.log")

    binaries = {}
    for variant in VARIANTS:
        log(f"Preparing {variant}")
        (results / f"{variant}.diff").write_text(prepare(variant, tool["binary"]))
        binaries[variant] = build(variant)
    if not (results / "transformed.diff").read_text().strip():
        fail("swift-async didn't rewrite any workload")

    runs = [(w, l, v) for w in args.workloads for l in args.latencies for v in VARIANTS]
    samples = {run: [] for run in runs}
    rng = random.Random(args.seed)

    server = start_server(args.port)
    try:
        with open(results / "runs.jsonl", "a") as checkpoint:
            for round_index in range(args.rounds):
                order = runs[:]
                rng.shuffle(order)
                log(f"Round {round_index + 1}/{args.rounds}: {len(order)} runs")

                for workload, latency, variant in order:
                    measured = run_once(binaries[variant], workload, latency, args)
                    samples[(workload, latency, variant)].append(measured)
                    checkpoint.write(json.dumps({"round": round_index, "workload": workload, "latency_ms": latency,
                                                 "variant": variant, **measured}) + "\n")
                    checkpoint.flush()
    finally:
        server.kill()

    meta = {
        "started": started.isoformat(timespec="seconds"),
        "tool": tool,
        "rounds": args.rounds,
        "iterations": args.iterations,
        "warmup": args.warmup,
        "seed": args.seed,
        "environment": env.snapshot(),
    }
    rows = summarize(samples, args)
    (results / "results.json").write_text(json.dumps({**meta, "results": rows}, indent=2) + "\n")
    write_summary(results / "summary.md", rows, meta)
    log(f"Wrote {results / 'summary.md'}")


if __name__ == "__main__":
    main()
