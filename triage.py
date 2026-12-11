#!/usr/bin/env python3
"""Triage of candidate projects: which ones can be benchmarked at all, before spending days on a real run.

Each project gets a short benchmark of its own (`bench.py all` with a few rounds, debug only), so one that fails
doesn't stop the others. The outcome is classified by the furthest phase it reached:

    python3 triage.py run                          # every project of candidates.json not triaged yet
    python3 triage.py run --projects swarm vapor   # only these (again, also when already triaged)
    python3 triage.py summary                      # results/triage/summary.{md,json} from what ran so far
    python3 triage.py functions                    # count the changed function bodies and reordered awaits again
    python3 triage.py baseline                     # only the original suites of the projects that can't be
                                                   # transformed yet, in results/triage/baseline/

Each project's outcome is in `results/triage/<project>.json`, pointing to its benchmark in `results/`.
"""

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

from bench import coverage, functions, log, report
from bench.config import load_projects
from bench.parse import parse_run
from bench.report import read_jsonl
from bench.runner import timed

ROOT = Path(__file__).resolve().parent
TRIAGE = ROOT / "results" / "triage"
WORK = ROOT / "work.noindex"
BASELINE = TRIAGE / "baseline"

# As bench.py runs the tests in debug
DEBUG_FLAGS = ["-c", "debug"]
TEST_ENV = {"SWIFT_DETERMINISTIC_HASHING": "1"}

# A suite shorter than this is dominated by start-up noise, so a change of the transformation can't be measured
MIN_SUITE_S = 1.0

# Waits after each failed clone of a project before trying again, the last attempt doesn't wait
CLONE_RETRY_WAITS_S = (60, 300, 0)

# The outcomes, from the earliest phase to a usable project
STATUSES = {
    "setup_failed": "bench.py stopped before preparing the project",
    "prepare_failed": "cloning or resolving the dependencies failed",
    "transform_failed": "swift-async failed (or timed out) on the project",
    "no_changes": "swift-async changed nothing, so there is nothing to compare",
    "baseline_build_failed": "the original project doesn't build",
    "transformed_build_failed": "the transformed project doesn't build, a finding about the tool",
    "baseline_tests_fail": "the original test suite fails or crashes",
    "transformed_tests_fail": "the original tests pass but the transformed ones don't, a finding about the tool",
    "different_tests": "the variants run different sets of tests",
    "no_tests": "no tests ran",
    "too_short": f"the suite takes less than {MIN_SUITE_S:.0f}s, too short to measure a change",
    "usable": "builds, transforms, and runs the same passing tests in both variants",
}


def classify(results: Path, project: str) -> dict:
    """The outcome of a project's benchmark in `results`, with what was measured along the way."""
    outcome: dict = {"results": str(results)}

    meta = json.loads((results / "meta.json").read_text())
    if not meta["projects"].get(project, {}).get("commit"):
        return {**outcome, "status": "prepare_failed"}

    transforms = [r for r in read_jsonl(results / "transform.jsonl") if r["project"] == project]
    if not transforms or any(r["exit_code"] != 0 or r["timed_out"] for r in transforms):
        last = transforms[-1] if transforms else {}
        return {**outcome, "status": "transform_failed", "transform_timed_out": last.get("timed_out", False)}

    measured = [r["wall_s"] for r in transforms if not r["warmup"]] or [r["wall_s"] for r in transforms]
    outcome.update({
        "transform_s": statistics.median(measured),
        "deterministic": len({r["diff_sha256"] for r in transforms}) == 1,
        "changed_files": len(transforms[-1]["changed_files"]),
    })
    outcome.update(verify_counts(results, project))

    diff = results / "diffs" / f"{project}.diff"
    text = diff.read_text() if diff.exists() else ""
    if not text.strip():
        return {**outcome, "status": "no_changes"}
    outcome["diff_lines"] = sum(
        1 for line in text.splitlines() if line[:1] in "+-" and not line.startswith(("+++", "---"))
    )
    # The function bodies the transformation changed and the await-expressions it reordered, see bench/functions.py
    if (WORK / project / "baseline").exists():
        outcome.update(functions.changed_functions(text, WORK / project / "baseline"))

    builds = {r["variant"]: r for r in read_jsonl(results / "builds.jsonl") if r["project"] == project}
    outcome["build_s"] = {v: round(r["wall_s"], 1) for v, r in builds.items()}
    for variant in ("baseline", "transformed"):
        if variant not in builds or builds[variant]["exit_code"] != 0:
            return {**outcome, "status": f"{variant}_build_failed"}

    sanity = {r["variant"]: r for r in read_jsonl(results / "sanity.jsonl") if r["project"] == project}
    if set(sanity) != {"baseline", "transformed"}:
        return {**outcome, "status": "baseline_tests_fail"}

    outcome["tests"] = len(sanity["baseline"]["test_names"])
    outcome["failed_tests"] = {v: r["failed_tests"][:10] for v, r in sanity.items() if r["failed_tests"]}
    if not sanity["baseline"]["ok"]:
        return {**outcome, "status": "baseline_tests_fail"}
    if not sanity["transformed"]["ok"]:
        return {**outcome, "status": "transformed_tests_fail"}
    if set(sanity["baseline"]["test_names"]) != set(sanity["transformed"]["test_names"]):
        return {**outcome, "status": "different_tests"}
    if not outcome["tests"]:
        return {**outcome, "status": "no_tests"}

    runs = [r for r in read_jsonl(results / "tests.jsonl") if r["project"] == project and not r["warmup"]]
    suite = {}
    for variant in ("baseline", "transformed"):
        times = [r["suite_s"] for r in runs if r["variant"] == variant and r["ok"]]
        suite[variant] = statistics.median(times) if times else sanity[variant]["suite_s"]
    outcome["suite_s"] = suite
    outcome["failed_runs"] = sum(1 for r in runs if not r["ok"])
    if suite["baseline"]:
        outcome["change_pct"] = 100 * (suite["transformed"] - suite["baseline"]) / suite["baseline"]

    if outcome["failed_runs"]:
        # Passed the sanity run but failed later: flaky, possibly because of the transformation
        failing = {r["variant"] for r in runs if not r["ok"]}
        return {**outcome, "status": "transformed_tests_fail" if failing == {"transformed"} else "baseline_tests_fail"}
    if (suite["baseline"] or 0) < MIN_SUITE_S:
        return {**outcome, "status": "too_short"}

    return {**outcome, "status": "usable"}


def triage(project: str, args: argparse.Namespace) -> dict:
    # A clone can fail for a while when GitHub throttles anonymous clones, which isn't about the project
    for attempt, wait in enumerate(CLONE_RETRY_WAITS_S):
        outcome = triage_once(project, args)
        if outcome["status"] != "prepare_failed" or "git " not in (outcome["error"] or ""):
            break
        if attempt < len(CLONE_RETRY_WAITS_S) - 1:
            log(f"{project}: cloning failed, retrying in {wait}s")
            time.sleep(wait)

    if args.clean:
        shutil.rmtree(WORK / project, ignore_errors=True)

    return outcome


def triage_once(project: str, args: argparse.Namespace) -> dict:
    # bench.py names a benchmark by the second it starts, so two may not start within the same second
    time.sleep(1.1)
    log(f"{project}: triage started")
    command = [
        sys.executable, str(ROOT / "bench.py"), "all",
        "--projects-file", str(args.projects_file), "--projects", project,
        "--configs", "debug", "--rounds", str(args.rounds), "--warmup", "0",
        "--transform-runs", str(args.transform_runs), "--transform-warmup", "0", "--timeout", str(args.timeout), "--tool-args", args.tool_args,
    ]
    log_path = TRIAGE / f"{project}.log"
    with open(log_path, "w") as sink:
        process = subprocess.run(command, cwd=ROOT, stdout=sink, stderr=subprocess.STDOUT)

    text = log_path.read_text()
    match = re.search(r"New benchmark in (\S+)", text)
    if not match:
        outcome = {"status": "setup_failed"}
    else:
        outcome = classify(Path(match.group(1)), project)

    tail = [line for line in text.splitlines() if line.startswith("error:")]
    outcome.update({"project": project, "exit_code": process.returncode, "error": tail[-1] if tail else None,
                    "log": str(log_path.relative_to(ROOT))})
    (TRIAGE / f"{project}.json").write_text(json.dumps(outcome, indent=2) + "\n")
    log(f"{project}: {outcome['status']}" + (f" ({outcome['error']})" if outcome["error"] else ""))

    return outcome


def baseline(project: str, args: argparse.Namespace) -> dict:
    """Builds and tests only the original project, for one that can't be transformed yet: whether its suite would be
    worth benchmarking once the tool handles it. Uses the working copy that `bench.py prepare` left behind."""
    directory = WORK / project / "baseline"
    logs = BASELINE / project
    logs.mkdir(parents=True, exist_ok=True)
    outcome: dict = {"project": project}

    if not (directory / ".git").exists():
        return {**outcome, "status": "not_prepared"}

    log(f"{project}: building the baseline")
    build = timed(["swift", "build", "--build-tests", *DEBUG_FLAGS], cwd=directory, log=logs / "build.log")
    outcome["build_s"] = round(build.wall_s, 1)
    if not build.ok:
        return {**outcome, "status": "build_failed"}

    runs = []
    for index in range(args.rounds):
        log(f"{project}: baseline test run {index + 1}/{args.rounds}")
        log_path, xunit = logs / f"test-{index}.log", logs / f"test-{index}.xml"
        timing = timed(
            ["swift", "test", "--skip-build", "--no-parallel", *DEBUG_FLAGS, "--xunit-output", str(xunit)],
            cwd=directory, env={**os.environ, **TEST_ENV}, log=log_path, timeout=args.timeout,
        )
        result = parse_run(log_path, xunit.with_name(f"{xunit.stem}-swift-testing.xml"))
        runs.append({
            "wall_s": timing.wall_s, "timed_out": timing.timed_out, "suite_s": result.suite_s,
            "passed": result.passed, "failed": result.failed, "skipped": result.skipped,
            "ok": timing.ok and not result.any_failure and result.suite_s is not None,
            "failed_tests": sorted(t for t, r in result.tests.items() if r.status == "failed")[:10],
        })

    suites = [r["suite_s"] for r in runs if r["suite_s"] is not None]
    outcome.update({
        "tests": max(r["passed"] + r["failed"] + r["skipped"] for r in runs),
        "passed": runs[-1]["passed"], "failed": runs[-1]["failed"],
        "suite_s": statistics.median(suites) if suites else None,
        "suite_range_s": [min(suites), max(suites)] if suites else None,
        "failed_tests": sorted({t for r in runs for t in r["failed_tests"]})[:10],
        "runs": runs,
    })

    if any(r["timed_out"] for r in runs):
        return {**outcome, "status": "timed_out"}
    if not outcome["tests"]:
        return {**outcome, "status": "no_tests"}
    if not all(r["ok"] for r in runs):
        # Failing in some runs but not all is flakiness, which the benchmark would have to tell apart from a regression
        status = "flaky" if any(r["ok"] for r in runs) else "tests_fail"
        return {**outcome, "status": status}
    if (outcome["suite_s"] or 0) < MIN_SUITE_S:
        return {**outcome, "status": "too_short"}

    return {**outcome, "status": "measurable"}


def baseline_summary() -> None:
    outcomes = {p.stem: json.loads(p.read_text()) for p in sorted(BASELINE.glob("*.json"))}
    triaged = {p.stem: json.loads(p.read_text()) for p in TRIAGE.glob("*.json") if p.stem != "summary"}

    def num(value, fmt):
        return format(value, fmt) if value is not None else ""

    lines = [
        "# Baselines of projects that can't be transformed yet", "",
        "| project | baseline | build s | tests | failed | suite s (median, range) | blocked by |",
        "|---|---|---|---|---|---|---|",
    ]
    order = ["measurable", "too_short", "flaky", "tests_fail", "timed_out", "no_tests", "build_failed", "not_prepared"]
    for name, o in sorted(outcomes.items(), key=lambda item: (order.index(item[1]["status"]), item[0])):
        blocked = triaged.get(name, {})
        low_high = o.get("suite_range_s")
        suite = f"{num(o.get('suite_s'), '.2f')} ({low_high[0]:.2f}–{low_high[1]:.2f})" if low_high else ""
        lines.append(
            f"| {name} | {o['status']} | {num(o.get('build_s'), '.0f')} | {num(o.get('tests'), 'd')} "
            f"| {num(o.get('failed'), 'd')} | {suite} | {blocked.get('crash') or blocked.get('note') or ''} |"
        )
    (BASELINE / "summary.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


def covered(args: argparse.Namespace) -> None:
    """The tests that run the transformed code of each usable project, see bench/coverage.py, and the time of only those,
    `covered_s`, in the report of its benchmark, from the times of the tests it measured, so nothing is run again"""
    names = args.projects or sorted(
        o["project"] for p in TRIAGE.glob("*.json") if p.stem != "summary"
        for o in [json.loads(p.read_text())] if o["status"] == "usable"
    )

    for name in names:
        outcome = json.loads((TRIAGE / f"{name}.json").read_text())
        results = Path(outcome["results"])
        path = results / "coverage.json"

        if not path.exists():
            log(f"{name}: finding the tests that run the transformed code")
            try:
                found = coverage.covering_tests(
                    WORK / name / "baseline", (results / "diffs" / f"{name}.diff").read_text(), WORK / name,
                    results / "logs" / name / "coverage", {**os.environ, **TEST_ENV}, args.timeout,
                )
            except RuntimeError as error:
                log(f"{name}: {error}")
                continue
            path.write_text(json.dumps({name: found}, indent=2) + "\n")

        report.write(results)
        stats = json.loads((results / "results.json").read_text())["projects"][0]["configs"]["debug"]["stats"]
        found = json.loads(path.read_text())[name]

        if "covered_s" not in stats:
            log(f"{name}: none of its {found['tests']} tests run the transformed code")
            continue

        b, t = stats["covered_s"]["baseline"]["median"], stats["covered_s"]["transformed"]["median"]
        c = stats["covered_s"]["comparison"]
        log(f"{name}: {len(found['covering'])} of {found['tests']} tests run it, {b:.3f}s → {t:.3f}s "
            f"({c['median_change_pct']:+.1f}%, 95% CI {c['ci95_pct'][0]:+.1f}% … {c['ci95_pct'][1]:+.1f}%)")


def verify_counts(results: Path, project: str) -> dict:
    """With `--verify`, the rewritten functions the tool kept and the ones it left as they were because a test failed
    on them, from the log of its last transformation: `Kept 6 of 8 rewritten functions` and `Reverted <file>:<line>
    <function>`. Empty without `--verify`"""
    logs = sorted((results / "logs" / project / "transform").glob("run-*.log"))
    if not logs:
        return {}
    text = logs[-1].read_text(errors="replace")
    kept = re.search(r"Kept (\d+) of (\d+) rewritten functions", text)
    if not kept:
        return {}
    return {
        "kept_functions": int(kept.group(1)),
        "planned_functions": int(kept.group(2)),
        "reverted": [line.strip() for line in re.findall(r"Reverted (.+)", text)],
    }


def count_functions(outcome: dict, force: bool = False) -> bool:
    """Adds the function bodies the transformation changed and the await-expressions it reordered to the outcome of a
    project, from its diff and its original sources in work.noindex, see bench/functions.py. For an outcome of a triage
    that ran before they were counted. True when it changed the outcome."""
    if "changed_functions" in outcome and not force:
        return False
    diff = Path(outcome.get("results") or "/nonexistent") / "diffs" / f"{outcome['project']}.diff"
    original = WORK / outcome["project"] / "baseline"
    if not diff.exists() or not diff.read_text().strip() or not original.exists():
        return False
    outcome.update(functions.changed_functions(diff.read_text(), original))
    return True


def summary(projects_file: Path, recount: bool = False) -> None:
    entries = {e["name"]: e for e in json.loads(projects_file.read_text())}
    outcomes = []
    for path in sorted(TRIAGE.glob("*.json")):
        if path.stem == "summary":
            continue
        outcome = json.loads(path.read_text())
        changed = count_functions(outcome, force=recount)
        # The functions `--verify` kept and left as they were, for an outcome of a triage that ran before they were read
        if "reverted" not in outcome and outcome.get("results") and Path(outcome["results"]).exists():
            found = verify_counts(Path(outcome["results"]), outcome["project"])
            outcome.update(found)
            changed = changed or bool(found)
        if changed:
            path.write_text(json.dumps(outcome, indent=2) + "\n")
        outcomes.append(outcome)
    order = list(STATUSES)
    outcomes.sort(key=lambda o: (-order.index(o["status"]), o["project"]))
    for outcome in outcomes:
        outcome["group"] = entries.get(outcome["project"], {}).get("_meta", {}).get("group")

    (TRIAGE / "summary.json").write_text(json.dumps(outcomes, indent=2) + "\n")

    def num(value, fmt):
        return format(value, fmt) if value is not None else ""

    lines = ["# Triage", "", f"{len(outcomes)} of {len(entries)} candidates triaged.", ""]
    for status in reversed(order):
        count = sum(1 for o in outcomes if o["status"] == status)
        if count:
            lines.append(f"- **{status}** ({count}): {STATUSES[status]}")
    lines += [
        "",
        "| project | group | status | transform s | files | diff lines | functions | reordered awaits | undone | tests "
        "| suite s (base → transf.) | change |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for o in outcomes:
        suite = o.get("suite_s") or {}
        suites = f"{num(suite.get('baseline'), '.2f')} → {num(suite.get('transformed'), '.2f')}" if suite else ""
        lines.append(
            f"| {o['project']} | {o['group'] or ''} | {o['status']} | {num(o.get('transform_s'), '.1f')} "
            f"| {num(o.get('changed_files'), 'd')} | {num(o.get('diff_lines'), 'd')} "
            f"| {num(o.get('changed_functions'), 'd')} | {num(o.get('reordered_awaits'), 'd')} "
            f"| {num(len(o['reverted']) if 'reverted' in o else None, 'd')} | {num(o.get('tests'), 'd')} "
            f"| {suites} | {num(o.get('change_pct'), '+.1f')}{'%' if 'change_pct' in o else ''} |"
        )
    # Why each project that didn't get to the tests stopped, e.g. the panic of the tool, see `crash` in its outcome
    failures = [o for o in outcomes if o.get("crash") or o.get("note")]
    if failures:
        lines += ["", "## Failures", ""]
        lines += [f"- **{o['project']}** ({o['status']}): {o.get('crash') or o.get('note')}" for o in failures]

    (TRIAGE / "summary.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["run", "summary", "baseline", "coverage", "functions"])
    parser.add_argument("--projects-file", type=Path, default=ROOT / "candidates.json")
    parser.add_argument("--projects", nargs="+", help="only these projects, also when already triaged")
    parser.add_argument("--rounds", type=int, default=3, help="measured rounds per variant (default: 3)")
    parser.add_argument("--timeout", type=float, default=900, help="seconds before a transform or test run is "
                        "killed (default: 900)")
    parser.add_argument("--clean", action="store_true", help="delete each project's working copies afterwards")
    parser.add_argument("--tool-args", default="", help="arguments of `swift-async fix`, see bench.py")
    parser.add_argument("--transform-runs", type=int, default=2, help="measured transformations (default: 2), 1 when "
                        "they're slow, e.g. with --verify")
    parser.add_argument("--triage-dir", type=Path, help="where the outcomes go, results/triage by default, so a triage "
                        "with other --tool-args doesn't replace it")
    args = parser.parse_args()
    args.projects_file = args.projects_file.resolve()
    global TRIAGE, BASELINE
    if args.triage_dir:
        TRIAGE = args.triage_dir.resolve()
        BASELINE = TRIAGE / "baseline"
    TRIAGE.mkdir(parents=True, exist_ok=True)

    if args.command == "coverage":
        covered(args)
        return

    if args.command == "functions":
        # Counts the changed function bodies and reordered awaits of every outcome again, then the summary
        summary(args.projects_file, recount=True)
        return

    if args.command == "baseline":
        BASELINE.mkdir(parents=True, exist_ok=True)
        if args.projects:
            names = args.projects
        else:
            # Every project that got its working copies but couldn't be transformed or built after transforming
            names = sorted(
                o["project"] for p in TRIAGE.glob("*.json") if p.stem != "summary"
                for o in [json.loads(p.read_text())] if o["status"] in ("transform_failed", "transformed_build_failed")
            )
            names = [n for n in names if not (BASELINE / f"{n}.json").exists()]
        log(f"Testing the baselines of {len(names)} projects")
        for name in names:
            outcome = baseline(name, args)
            (BASELINE / f"{name}.json").write_text(json.dumps(outcome, indent=2) + "\n")
            log(f"{name}: {outcome['status']}")
        baseline_summary()
        return

    if args.command == "run":
        names = [p.name for p in load_projects(args.projects_file, args.projects)]
        if not args.projects:
            names = [n for n in names if not (TRIAGE / f"{n}.json").exists()]
        log(f"Triaging {len(names)} projects")
        for name in names:
            try:
                triage(name, args)
            except KeyboardInterrupt:
                log(f"Interrupted during {name}, run `triage.py run` again to continue")
                sys.exit(130)

    summary(args.projects_file)


if __name__ == "__main__":
    main()
