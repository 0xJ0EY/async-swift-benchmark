#!/usr/bin/env python3
"""Benchmarks the swift-async transformations: the time to transform each project, and its test suite before and after.

    python3 bench.py all                 # a new benchmark in results/<timestamp>/, see README.md
    python3 bench.py all --results DIR   # resumes one, with the settings it was started with
    python3 bench.py report              # rebuilds results.json of the latest benchmark

The phases (prepare, transform, build, test, report) can also run on their own, on the latest results directory.
Every measurement is appended to a checkpoint (`*.jsonl`) as soon as it's taken, so an interrupted benchmark resumes
where it stopped.
"""

import argparse
import datetime
import hashlib
import json
import os
import random
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from bench import coverage, env, fail, log, report, workspace
from bench.config import CONFIGS, Project, load_projects
from bench.parse import parse_run
from bench.runner import timed

ROOT = Path(__file__).resolve().parent
RESULTS = ROOT / "results"

# Hash randomization reorders dictionaries and sets between runs, which changes timings for no reason
TEST_ENV = {"SWIFT_DETERMINISTIC_HASHING": "1"}

# `@testable import` needs testability, which release builds don't have by default
CONFIG_FLAGS = {
    "debug": ["-c", "debug"],
    "release": ["-c", "release", "-Xswiftc", "-enable-testing"],
}


@dataclass
class Context:
    results: Path
    meta: dict
    projects: list[Project]

    @property
    def settings(self) -> dict:
        return self.meta["settings"]

    @property
    def variants(self) -> list[str]:
        return self.settings["variants"]

    def configs(self, project: Project) -> list[str]:
        return [c for c in project.configs if c in self.settings["configs"]]

    def logs(self, *parts: str) -> Path:
        directory = self.results.joinpath("logs", *parts)
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def append(self, checkpoint: str, record: dict) -> None:
        with open(self.results / f"{checkpoint}.jsonl", "a") as file:
            file.write(json.dumps(record) + "\n")

    def records(self, checkpoint: str) -> list[dict]:
        return report.read_jsonl(self.results / f"{checkpoint}.jsonl")

    def save_meta(self) -> None:
        (self.results / "meta.json").write_text(json.dumps(self.meta, indent=2) + "\n")

    def relative(self, path: Path) -> str:
        return str(path.relative_to(self.results))


def swift_flags(config: str) -> list[str]:
    return CONFIG_FLAGS[config]


# Phases


def phase_tool(ctx: Context) -> Path:
    """Builds the tool, which must be the same binary for the whole benchmark."""
    tool = workspace.build_tool(Path(ctx.settings["tool_source"]), ctx.logs() / "tool-build.log")

    previous = ctx.meta.get("tool")
    if previous and previous["binary_sha256"] != tool["binary_sha256"]:
        fail(
            "the tool binary changed since this benchmark started, start a new benchmark instead "
            f"(was {previous['binary_sha256'][:12]}, now {tool['binary_sha256'][:12]})"
        )

    ctx.meta["tool"] = tool
    ctx.save_meta()

    return Path(tool["binary"])


def phase_prepare(ctx: Context) -> None:
    for project in ctx.projects:
        commit = workspace.prepare(project, ctx.variants, ctx.logs(project.name))
        ctx.meta["projects"][project.name]["commit"] = commit
        ctx.save_meta()


def phase_transform(ctx: Context, binary: Path) -> None:
    if ctx.settings["aa"]:
        log("A/A benchmark: nothing is transformed")
        return

    total = ctx.settings["transform_warmup"] + ctx.settings["transform_runs"]

    for project in ctx.projects:
        directory = workspace.variant_dir(project, "transformed")
        done = [r for r in ctx.records("transform") if r["project"] == project.name]

        for index in range(len(done), total):
            warmup = index < ctx.settings["transform_warmup"]
            log(f"{project.name}: transform run {index + 1}/{total}{' (warm-up)' if warmup else ''}")

            workspace.reset_sources(directory)
            timing = timed(
                [str(binary), "fix", "--skip-tests", *ctx.settings.get("tool_args", []), str(directory)],
                cwd=directory,
                log=ctx.logs(project.name, "transform") / f"run-{index}.log",
                timeout=ctx.settings["timeout"],
            )

            text = workspace.diff(directory)
            ctx.append("transform", {
                "project": project.name,
                "index": index,
                "warmup": warmup,
                **timing.as_dict(),
                "diff_sha256": hashlib.sha256(text.encode()).hexdigest(),
                "changed_files": workspace.changed_files(directory),
            })

            if not timing.ok:
                fail(f"{project.name}: the transformation failed, see {ctx.logs(project.name, 'transform')}")

        records = [r for r in ctx.records("transform") if r["project"] == project.name]
        hashes = {r["diff_sha256"] for r in records}
        if len(hashes) > 1:
            log(f"{project.name}: warning, the transformation isn't deterministic ({len(hashes)} different diffs)")

        # After a resumed benchmark, the working copy may not hold the last transformation, which is the one tested
        text = workspace.diff(directory)
        if hashlib.sha256(text.encode()).hexdigest() != records[-1]["diff_sha256"]:
            log(f"{project.name}: re-applying the transformation (untimed)")
            workspace.reset_sources(directory)
            timed([str(binary), "fix", "--skip-tests", *ctx.settings.get("tool_args", []), str(directory)], cwd=directory)
            text = workspace.diff(directory)

        diffs = ctx.results / "diffs"
        diffs.mkdir(exist_ok=True)
        (diffs / f"{project.name}.diff").write_text(text)

        if not text.strip():
            fail(f"{project.name}: the transformation changed nothing, so there is nothing to compare")

        log(f"{project.name}: {len(records[-1]['changed_files'])} files transformed")


def phase_coverage(ctx: Context) -> None:
    """The tests that run the code the transformation changed, from code coverage of the baseline, which the report
    times apart from the rest of the suite (`covered_s`), see bench/coverage.py. Checkpointed per project."""
    if ctx.settings["aa"] or not ctx.settings.get("coverage", False):
        return

    path = ctx.results / "coverage.json"
    done = json.loads(path.read_text()) if path.exists() else {}

    for project in ctx.projects:
        diff = ctx.results / "diffs" / f"{project.name}.diff"
        if project.name in done or not diff.exists():
            continue

        log(f"{project.name}: finding the tests that run the transformed code")
        result = coverage.covering_tests(
            workspace.variant_dir(project, "baseline"),
            diff.read_text(),
            workspace.WORK / project.name,
            ctx.logs(project.name, "coverage"),
            {**os.environ, **TEST_ENV},
            ctx.settings["timeout"],
        )

        done[project.name] = result
        path.write_text(json.dumps(done, indent=2) + "\n")
        log(f"{project.name}: {len(result['covering'])} of {result['tests']} tests run the transformed code")


def phase_build(ctx: Context) -> None:
    for project in ctx.projects:
        for config in ctx.configs(project):
            for variant in ctx.variants:
                log(f"{project.name}: building {variant} ({config})")
                path = ctx.logs(project.name, config) / f"build-{variant}.log"
                timing = timed(
                    ["swift", "build", "--build-tests", *swift_flags(config)],
                    cwd=workspace.variant_dir(project, variant),
                    log=path,
                )
                ctx.append("builds", {
                    "project": project.name,
                    "config": config,
                    "variant": variant,
                    **timing.as_dict(),
                    "log": ctx.relative(path),
                })

                if not timing.ok:
                    log(f"{project.name}: building {variant} ({config}) failed, see {path}")


def run_tests(ctx: Context, project: Project, config: str, variant: str, name: str) -> tuple[dict, set[str]]:
    """One `swift test` of a prebuilt variant, as a record for a checkpoint, and the names of the tests that ran."""
    logs = ctx.logs(project.name, config)
    log_path = logs / f"{name}-{variant}.log"
    xunit = logs / f"{name}-{variant}.xml"

    record = {
        "load_avg_1m": os.getloadavg()[0],
        "thermal": env.thermal_state(),
    }

    timing = timed(
        ["swift", "test", "--skip-build", "--no-parallel", *swift_flags(config), "--xunit-output", str(xunit)],
        cwd=workspace.variant_dir(project, variant),
        env={**os.environ, **TEST_ENV},
        log=log_path,
        timeout=ctx.settings["timeout"],
    )

    # Swift Testing writes `<name>-swift-testing.xml` next to the requested file
    result = parse_run(log_path, xunit.with_name(f"{xunit.stem}-swift-testing.xml"))

    record.update({
        **timing.as_dict(),
        "cpu_s": timing.user_s + timing.sys_s,
        "suite_s": result.suite_s,
        "xctest_s": result.xctest_s,
        "swift_testing_s": result.swift_testing_s,
        "passed": result.passed,
        "failed": result.failed,
        "skipped": result.skipped,
        "ok": timing.ok and not result.any_failure and result.suite_s is not None,
        "tests": {test: r.duration_s for test, r in sorted(result.tests.items()) if r.status == "passed"},
        "failed_tests": sorted(test for test, r in result.tests.items() if r.status == "failed"),
        "log": ctx.relative(log_path),
    })

    return record, set(result.tests)


def sanity_check(ctx: Context, project: Project, config: str) -> bool:
    """One run per variant, which must run the same tests; it also shows how long the benchmark will take."""
    done = {(r["variant"]): r for r in ctx.records("sanity") if r["project"] == project.name and r["config"] == config}

    for variant in ctx.variants:
        if variant in done:
            continue

        log(f"{project.name}: sanity run of {variant} ({config})")
        record, names = run_tests(ctx, project, config, variant, "sanity")
        record = {"project": project.name, "config": config, "variant": variant, **record}
        record["test_names"] = sorted(names)
        record.pop("tests")
        ctx.append("sanity", record)
        done[variant] = record

        if not record["ok"]:
            log(f"{project.name}: warning, the sanity run of {variant} ({config}) failed: {record['failed_tests']}")

    names = [set(done[v]["test_names"]) for v in ctx.variants]
    if any(n != names[0] for n in names):
        only = {v: sorted(set(done[v]["test_names"]) - names[0]) for v in ctx.variants[1:]}
        missing = {v: sorted(names[0] - set(done[v]["test_names"])) for v in ctx.variants[1:]}
        log(f"{project.name} ({config}): the variants run different tests, skipping (extra {only}, missing {missing})")
        return False

    if not names[0]:
        log(f"{project.name} ({config}): no tests ran, skipping")
        return False

    rounds = ctx.settings["warmup"] + ctx.settings["rounds"]
    per_round = sum(done[v]["wall_s"] for v in ctx.variants) + ctx.settings["cooldown"] * len(ctx.variants)
    log(f"{project.name} ({config}): {len(names[0])} tests, ~{rounds * per_round / 60:.0f} min for {rounds} rounds")

    return True


def phase_test(ctx: Context) -> None:
    builds = report.latest(ctx.records("builds"), "project", "config", "variant")

    for project in ctx.projects:
        for config in ctx.configs(project):
            if any(builds.get((project.name, config, v), {}).get("exit_code") != 0 for v in ctx.variants):
                log(f"{project.name} ({config}): not every variant built, skipping")
                continue

            if not sanity_check(ctx, project, config):
                continue

            done = {
                (r["round"], r["variant"])
                for r in ctx.records("tests")
                if r["project"] == project.name and r["config"] == config
            }
            rounds = ctx.settings["warmup"] + ctx.settings["rounds"]

            for round in range(rounds):
                # A randomized block: each round runs every variant once, in an order of its own, so drift over
                # time (thermals, background work) and the order itself affect all variants alike. The order only
                # depends on the seed and the round, so a resumed benchmark keeps it.
                order = random.Random(f"{ctx.settings['seed']}/{project.name}/{config}/{round}").sample(
                    ctx.variants, k=len(ctx.variants)
                )

                for position, variant in enumerate(order):
                    if (round, variant) in done:
                        continue

                    warmup = round < ctx.settings["warmup"]
                    log(
                        f"{project.name} ({config}): round {round + 1}/{rounds}{' (warm-up)' if warmup else ''}, "
                        f"{variant}"
                    )

                    if ctx.settings["cooldown"]:
                        time.sleep(ctx.settings["cooldown"])

                    record, _ = run_tests(ctx, project, config, variant, f"round-{round:03d}")
                    ctx.append("tests", {
                        "project": project.name,
                        "config": config,
                        "round": round,
                        "position": position,
                        "warmup": warmup,
                        "variant": variant,
                        **record,
                    })

                    status = f"{record['suite_s']:.2f}s in tests" if record["ok"] else "FAILED"
                    log(f"  {record['wall_s']:.2f}s, {status}")


def phase_report(ctx: Context) -> None:
    path = report.write(ctx.results)
    document = json.loads(path.read_text())

    for project in document["projects"]:
        transform = project["transform"]
        if transform and transform["stats"]["wall_s"].get("n"):
            t = transform["stats"]["wall_s"]
            log(f"{project['name']}: transformation {t['median']:.3f}s median (n={t['n']}, CV {t['cv']:.1%})")

        for config, data in project["configs"].items():
            suite = data["stats"].get("suite_s")
            if suite and suite["comparison"]:
                c = suite["comparison"]
                low, high = c["ci95_pct"]
                a, b = ctx.variants
                log(
                    f"{project['name']} ({config}): suite {suite[a]['median']:.2f}s → {suite[b]['median']:.2f}s, "
                    f"{c['median_change_pct']:+.2f}% [95% CI {low:+.2f}%, {high:+.2f}%], p={c['mann_whitney_p']:.3g}"
                )
            for warning in data["warnings"]:
                log(f"{project['name']} ({config}): warning, {warning}")

    log(f"Results in {path}")


# Command line


def latest_results() -> Path:
    candidates = sorted(p for p in RESULTS.glob("*") if (p / "meta.json").exists())
    if not candidates:
        fail("no benchmark yet, start one with `bench.py all`")

    return candidates[-1]


def create_results(args: argparse.Namespace) -> Path:
    stamp = datetime.datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
    results = RESULTS / (stamp + ("-aa" if args.aa else ""))
    results.mkdir(parents=True)

    projects = load_projects(args.projects_file, args.projects)
    settings = {
        "rounds": args.rounds,
        "warmup": args.warmup,
        "transform_runs": args.transform_runs,
        "transform_warmup": args.transform_warmup,
        "configs": args.configs,
        "projects": [p.name for p in projects],
        "seed": args.seed if args.seed is not None else random.SystemRandom().randrange(2**32),
        "cooldown": args.cooldown,
        "timeout": args.timeout,
        "aa": args.aa,
        "coverage": args.coverage,
        "tool_args": args.tool_args.split(),
        "variants": ["baseline", "baseline-aa"] if args.aa else ["baseline", "transformed"],
        "bootstrap_iterations": args.bootstrap_iterations,
        "tool_source": str(args.tool_source.resolve()),
        "projects_file": str(args.projects_file.resolve()),
        "test_env": TEST_ENV,
        "swift_flags": {c: CONFIG_FLAGS[c] for c in args.configs},
    }
    meta = {
        "settings": settings,
        "environment": env.snapshot(),
        "projects": {
            p.name: {"source": p.source, "configs": [c for c in p.configs if c in args.configs]} for p in projects
        },
    }
    (results / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    log(f"New benchmark in {results} (seed {settings['seed']})")

    return results


def open_results(args: argparse.Namespace) -> Context:
    if args.command == "all" and args.results is None:
        results = create_results(args)
    else:
        results = args.results.resolve() if args.results else latest_results()
        if not (results / "meta.json").exists():
            fail(f"{results} isn't a benchmark (no meta.json)")
        log(f"Continuing the benchmark in {results}, with the settings it was started with")

    meta = json.loads((results / "meta.json").read_text())
    projects = load_projects(Path(meta["settings"]["projects_file"]), meta["settings"]["projects"])

    return Context(results=results, meta=meta, projects=projects)


def keep_awake() -> None:
    """Keeps the machine (display, disk and system) from sleeping until this process exits."""
    try:
        subprocess.Popen(["caffeinate", "-dims", "-w", str(os.getpid())])
    except OSError:
        log("warning: caffeinate is unavailable, make sure the machine doesn't sleep")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "command", choices=["all", "prepare", "transform", "build", "coverage", "test", "report"],
        help="the phase(s) to run"
    )
    parser.add_argument("--results", type=Path, help="the benchmark to continue (default: a new one for `all`, "
                        "the latest one otherwise)")

    new = parser.add_argument_group("settings of a new benchmark (fixed once it starts)")
    new.add_argument("--rounds", type=int, default=30, help="measured test runs per variant (default: 30)")
    new.add_argument("--warmup", type=int, default=2, help="discarded rounds before measuring (default: 2)")
    new.add_argument("--transform-runs", type=int, default=10, help="measured transformations (default: 10)")
    new.add_argument("--transform-warmup", type=int, default=2, help="discarded transformations (default: 2)")
    new.add_argument("--configs", nargs="+", choices=CONFIGS, default=list(CONFIGS))
    new.add_argument("--projects", nargs="+", help="only these projects of the projects file (default: all)")
    new.add_argument("--projects-file", type=Path, default=ROOT / "projects.json")
    new.add_argument("--tool-source", type=Path, default=ROOT / "async-swift-source")
    new.add_argument("--seed", type=int, help="seed of the run order and bootstrap (default: random, saved)")
    new.add_argument("--cooldown", type=float, default=0, help="seconds of idle before each test run (default: 0)")
    new.add_argument("--timeout", type=float, default=1800, help="seconds before a run is killed (default: 1800)")
    new.add_argument("--bootstrap-iterations", type=int, default=10_000)
    new.add_argument("--aa", action="store_true",
                     help="A/A calibration: compare the baseline with an identical copy instead of the transformed one")
    new.add_argument("--tool-args", default="",
                     help="arguments of `swift-async fix`, e.g. \"--verify --overlap-awaited-calls\", where --verify keeps only "
                          "the rewrites the tests pass with, which runs the test suite while it transforms")
    new.add_argument("--coverage", action="store_true",
                     help="find the tests that run the transformed code, from code coverage of the baseline, which the "
                          "report times apart as covered_s")

    args = parser.parse_args()
    # A single transform run is enough when it's slow, e.g. with --verify, which runs the test suite, but then there is
    # no spread of its time
    if args.rounds < 2 or args.transform_runs < 1:
        fail("at least 2 rounds and 1 transform run are needed")

    ctx = open_results(args)
    command = args.command

    if command in ("all", "transform", "test"):
        keep_awake()

    try:
        if command in ("all", "prepare"):
            phase_prepare(ctx)
        if command in ("all", "transform"):
            phase_transform(ctx, phase_tool(ctx))
        if command in ("all", "build"):
            phase_build(ctx)
        if command in ("all", "coverage"):
            phase_coverage(ctx)
        if command in ("all", "test"):
            phase_test(ctx)
        if command in ("all", "report"):
            phase_report(ctx)
    except KeyboardInterrupt:
        log(f"Interrupted, continue with `bench.py {command} --results {ctx.results}`")
        sys.exit(130)
    except RuntimeError as error:
        fail(str(error))


if __name__ == "__main__":
    main()
