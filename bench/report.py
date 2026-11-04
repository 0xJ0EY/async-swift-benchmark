"""`results.json`, computed from the checkpoints of a results directory, so it can be rebuilt at any time."""

import datetime
import json
from collections import defaultdict
from pathlib import Path

from . import stats
from .parse import parse_run

SCHEMA_VERSION = 1

# The metrics of a test run that are compared, `suite_s` is the primary one, as it excludes SwiftPM's start-up
METRICS = ("suite_s", "xctest_s", "swift_testing_s", "wall_s", "cpu_s")

# A coefficient of variation above this suggests the machine was noisy or more rounds are needed
CV_WARNING = 0.03
SIGNIFICANCE = 0.05


def reparsed(record: dict, results: Path) -> dict:
    """A test run as its log gives it with the parser as it is now, so a fix of the parser, e.g. of the summaries of
    skipped XCTest tests, also applies to the runs that were measured before it. The measured times stay as they are"""
    log_path = results / record["log"] if record.get("log") else None
    if log_path is None or not log_path.exists():
        return record

    result = parse_run(log_path, log_path.with_name(f"{log_path.stem}-swift-testing.xml"))

    return {
        **record,
        "suite_s": result.suite_s,
        "xctest_s": result.xctest_s,
        "swift_testing_s": result.swift_testing_s,
        "passed": result.passed,
        "failed": result.failed,
        "skipped": result.skipped,
        "ok": record["exit_code"] == 0 and not record["timed_out"] and not result.any_failure and result.suite_s is not None,
        "tests": {test: r.duration_s for test, r in sorted(result.tests.items()) if r.status == "passed"},
        "failed_tests": sorted(test for test, r in result.tests.items() if r.status == "failed"),
    }


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []

    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def latest(records: list[dict], *keys: str) -> dict[tuple, dict]:
    """The last record of each combination of `keys`, e.g. the latest build of each project, config and variant."""
    result = {}
    for record in records:
        result[tuple(record[key] for key in keys)] = record

    return result


def _transform(name: str, records: list[dict], diff_path: Path, results: Path) -> dict | None:
    runs = [r for r in records if r["project"] == name]
    if not runs:
        return None

    measured = [r for r in runs if not r["warmup"] and r["exit_code"] == 0 and not r["timed_out"]]
    hashes = {r["diff_sha256"] for r in runs if r["exit_code"] == 0}
    last = runs[-1]

    return {
        "runs": [{k: r[k] for k in ("index", "wall_s", "user_s", "sys_s", "exit_code", "timed_out")} for r in measured],
        "warmup_runs": sum(1 for r in runs if r["warmup"]),
        "failed_runs": sum(1 for r in runs if r["exit_code"] != 0 or r["timed_out"]),
        "stats": {
            "wall_s": stats.describe([r["wall_s"] for r in measured]),
            "cpu_s": stats.describe([r["user_s"] + r["sys_s"] for r in measured]),
        },
        # Every run produced the same diff
        "deterministic": len(hashes) == 1,
        "diff_sha256": last.get("diff_sha256"),
        "changed_files": last.get("changed_files", []),
        "diff_path": str(diff_path.relative_to(results)) if diff_path.exists() else None,
    }


def _config(
    name: str, config: str, variants: list[str], records: list[dict], builds: dict, sanity: dict, settings: dict,
    covering: set[str] | None = None,
) -> dict:
    runs = sorted(
        (r for r in records if r["project"] == name and r["config"] == config),
        key=lambda r: (r["round"], r["position"]),
    )
    measured = [r for r in runs if not r["warmup"]]
    ok = {v: [r for r in measured if r["variant"] == v and r["ok"]] for v in variants}
    baseline, other = variants

    warnings = []
    seed = settings["seed"]

    # The time of the tests that run the transformed code, `covered_s`, from the time of each of them in a run, see
    # bench/coverage.py, as the rest of the suite runs the same code in both variants
    def covered_s(run: dict) -> float | None:
        if not covering:
            return None
        return sum(duration for test, duration in run["tests"].items() if test in covering)

    metric_stats = {}
    for metric in METRICS + ("covered_s",):
        if metric == "covered_s":
            samples = {v: [s for r in ok[v] if (s := covered_s(r)) is not None] for v in variants}
        else:
            samples = {v: [r[metric] for r in ok[v] if r.get(metric) is not None] for v in variants}
        if not any(samples.values()):
            continue

        entry = {v: stats.describe(samples[v]) for v in variants}
        entry["comparison"] = stats.compare(
            samples[baseline], samples[other], iterations=settings["bootstrap_iterations"], seed=seed
        )
        metric_stats[metric] = entry

        if metric == "suite_s":
            for v in variants:
                cv = entry[v].get("cv")
                if cv is not None and cv > CV_WARNING:
                    warnings.append(f"{v}: suite_s varies {cv:.1%} (CV > {CV_WARNING:.0%}), consider more rounds")

    # Per test case, from the runs where it passed, so a failing test doesn't count with the time it took to fail
    durations: dict[str, dict[str, list[float]]] = defaultdict(lambda: {v: [] for v in variants})
    for v in variants:
        for run in ok[v]:
            for test, duration in run["tests"].items():
                durations[test][v].append(duration)

    per_test = []
    for test, samples in durations.items():
        comparison = stats.compare(samples[baseline], samples[other], iterations=0)
        if comparison is None:
            continue

        per_test.append({
            "name": test,
            "n": {v: len(samples[v]) for v in variants},
            "median_s": {v: stats.describe(samples[v])["median"] for v in variants},
            "hl_shift_s": comparison["hl_shift_s"],
            "hl_ci95_s": comparison["hl_ci95_s"],
            "median_change_pct": comparison["median_change_pct"],
            "p": comparison["mann_whitney_p"],
            "covers_transformation": covering is not None and test in covering,
        })

    for entry, adjusted in zip(per_test, stats.benjamini_hochberg([t["p"] for t in per_test])):
        entry["p_bh"] = adjusted
        low, high = entry["hl_ci95_s"]
        entry["significant"] = adjusted < SIGNIFICANCE and (low > 0 or high < 0)

    per_test.sort(key=lambda t: (t["p_bh"], t["p"], t["name"]))

    failed_tests: dict[str, dict[str, int]] = {v: defaultdict(int) for v in variants}
    for run in measured:
        for test in run["failed_tests"]:
            failed_tests[run["variant"]][test] += 1

    failures = {v: sum(1 for r in measured if r["variant"] == v and not r["ok"]) for v in variants}
    for v, count in failures.items():
        if count:
            warnings.append(f"{v}: {count} of {sum(1 for r in measured if r['variant'] == v)} runs failed")

    throttled = [r for r in runs if any(value < 100 for key, value in r["thermal"].items() if "Limit" in key)]
    if throttled:
        warnings.append(f"the CPU was throttled (thermal limit < 100) before {len(throttled)} runs")

    return {
        "build": {v: builds.get((name, config, v)) for v in variants},
        "sanity": {v: sanity.get((name, config, v)) for v in variants},
        "runs": runs,
        "stats": metric_stats,
        "per_test": per_test,
        "failures": failures,
        "failed_tests": {v: dict(sorted(tests.items())) for v, tests in failed_tests.items()},
        "warnings": warnings,
    }


def write(results: Path) -> Path:
    meta = json.loads((results / "meta.json").read_text())
    settings = meta["settings"]
    variants = settings["variants"]

    transforms = read_jsonl(results / "transform.jsonl")
    tests = [reparsed(r, results) for r in read_jsonl(results / "tests.jsonl")]
    builds = {
        key: {k: r[k] for k in ("wall_s", "user_s", "sys_s", "exit_code", "timed_out", "log")}
        for key, r in latest(read_jsonl(results / "builds.jsonl"), "project", "config", "variant").items()
    }
    sanity = {
        key: {k: v for k, v in r.items() if k not in ("project", "config", "variant", "test_names")}
        for key, r in latest(read_jsonl(results / "sanity.jsonl"), "project", "config", "variant").items()
    }

    # The tests that run the transformed code, by project, see bench/coverage.py
    coverage_path = results / "coverage.json"
    coverage = json.loads(coverage_path.read_text()) if coverage_path.exists() else {}

    projects = []
    for name, project in meta["projects"].items():
        covering = set(coverage[name]["covering"]) if name in coverage else None
        projects.append({
            "name": name,
            "source": project["source"],
            "commit": project.get("commit"),
            "transform": _transform(name, transforms, results / "diffs" / f"{name}.diff", results),
            "coverage": coverage.get(name),
            "configs": {
                config: _config(name, config, variants, tests, builds, sanity, settings, covering)
                for config in project["configs"]
            },
        })

    document = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "settings": settings,
        "environment": meta["environment"],
        "tool": meta.get("tool"),
        "projects": projects,
    }

    path = results / "results.json"
    path.write_text(json.dumps(document, indent=2) + "\n")

    return path
