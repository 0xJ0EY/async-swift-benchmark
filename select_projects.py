#!/usr/bin/env python3
"""Completes the dataset of the thesis to 20 projects, with projects picked by chance from `async_2500.json`.

The dataset (`dataset.json`) starts with the 18 candidates of `candidates.json` whose original test suite passes. A
project of the dataset that was never tested (`--verify`, grpc-swift-2 by default) is tested first and removed if its
suite doesn't pass. Then repositories of `async_2500.json` that were never a candidate are tried in a random order
(seeded), until the dataset has `--target` projects. A repository is accepted when, at its current commit:

  1. it has a `Package.swift` with a test target,
  2. `swift build --build-tests -c debug` succeeds within the timeout,
  3. `swift test --skip-build --no-parallel -c debug` runs at least one test, and every test passes, within the timeout.

This is the rule the other projects of the dataset had to meet. Every attempt, accepted or not, is in
`results/selection/attempts.jsonl` with its reason, and its logs in `results/selection/<name>/`. Interrupted, it
continues where it stopped: a repository that was tried already is not tried again.

    python3 select_projects.py                 # until the dataset has 20 projects
    python3 select_projects.py --target 20 --seed 20261201
"""

import argparse
import datetime
import json
import os
import random
import re
import shutil
import sys
from pathlib import Path

from bench import log
from bench.parse import parse_run
from bench.runner import output, timed

ROOT = Path(__file__).resolve().parent
SELECTION = ROOT / "results" / "selection"
WORK = ROOT / "work.noindex" / "selection"
TEST_ENV = {"SWIFT_DETERMINISTIC_HASHING": "1"}

# The candidates of `candidates.json` whose original test suite passes, see the triage
DATASET = [
    "codexkit", "kwwk", "kaset", "open-agent-sdk-swift", "swift-nio", "vapor", "swiftmail", "imsg", "swift-sdk",
    "swiftbash", "mailfoundation", "skipstone", "asc-mcp", "elementary", "swift-jobs", "swift-async-algorithms",
    "swift-llbuild2", "grpc-swift-2",
]


def repo_name(url: str) -> str:
    return url.rstrip("/").removesuffix(".git").split("/")[-1].lower()


def check(name: str, url: str, timeout: float, commit: str | None = None) -> dict:
    """Clones the repository (at `commit`, or its default branch) and runs its tests as the rule above says."""
    directory, logs = WORK / name, SELECTION / name
    shutil.rmtree(directory, ignore_errors=True)
    logs.mkdir(parents=True, exist_ok=True)
    attempt: dict = {"name": name, "repository": url.removesuffix(".git"), "tried": datetime.datetime.now().isoformat(timespec="seconds")}

    try:
        if commit:
            output(["git", "clone", "--quiet", "--filter=blob:none", url, str(directory)])
            output(["git", "checkout", "--quiet", commit], cwd=directory)
        else:
            output(["git", "clone", "--quiet", "--depth", "1", url, str(directory)])
        attempt["commit"] = output(["git", "rev-parse", "HEAD"], cwd=directory)
    except RuntimeError as error:
        return {**attempt, "accepted": False, "reason": f"clone failed: {error}"}

    manifest = directory / "Package.swift"
    if not manifest.exists():
        return {**attempt, "accepted": False, "reason": "no Package.swift"}
    if not re.search(r"\.testTarget\s*\(", manifest.read_text(errors="replace")):
        return {**attempt, "accepted": False, "reason": "no test target"}

    log(f"{name}: building")
    build = timed(["swift", "build", "--build-tests", "-c", "debug"], cwd=directory, log=logs / "build.log", timeout=timeout)
    attempt["build_s"] = round(build.wall_s, 1)
    if not build.ok:
        reason = "build timed out" if build.timed_out else "doesn't build"
        return {**attempt, "accepted": False, "reason": reason}

    log(f"{name}: testing")
    log_path, xunit = logs / "test.log", logs / "test.xml"
    run = timed(["swift", "test", "--skip-build", "--no-parallel", "-c", "debug", "--xunit-output", str(xunit)],
                cwd=directory, env={**os.environ, **TEST_ENV}, log=log_path, timeout=timeout)
    result = parse_run(log_path, xunit.with_name(f"{xunit.stem}-swift-testing.xml"))
    attempt.update({"test_s": round(run.wall_s, 1), "suite_s": result.suite_s,
                    "passed": result.passed, "failed": result.failed, "skipped": result.skipped})

    if run.timed_out:
        return {**attempt, "accepted": False, "reason": "tests take longer than the timeout"}
    if result.passed + result.failed == 0:
        return {**attempt, "accepted": False, "reason": "no tests ran"}
    if not run.ok or result.any_failure:
        return {**attempt, "accepted": False, "reason": "tests fail"}

    return {**attempt, "accepted": True, "reason": None}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--target", type=int, default=20, help="projects in the dataset (default: 20)")
    parser.add_argument("--seed", type=int, default=20261201, help="seed of the random order (default: 20261201)")
    parser.add_argument("--timeout", type=float, default=900, help="seconds for the build and for the tests (default: 900)")
    parser.add_argument("--max-tries", type=int, default=60, help="new repositories to try at most (default: 60)")
    parser.add_argument("--verify", nargs="*", default=["grpc-swift-2"], help="projects of the dataset to test first")
    args = parser.parse_args()

    SELECTION.mkdir(parents=True, exist_ok=True)
    attempts_path = SELECTION / "attempts.jsonl"
    attempts = [json.loads(line) for line in attempts_path.read_text().splitlines()] if attempts_path.exists() else []

    def record(attempt: dict) -> None:
        attempts.append(attempt)
        with open(attempts_path, "a") as sink:
            sink.write(json.dumps(attempt) + "\n")
        log(f"{attempt['name']}: " + ("accepted" if attempt["accepted"] else f"discarded, {attempt['reason']}"))

    candidates = {e["name"]: e for e in json.loads((ROOT / "candidates.json").read_text())}
    dataset_path = ROOT / "dataset.json"
    if dataset_path.exists():
        dataset = json.loads(dataset_path.read_text())
    else:
        dataset = [candidates[name] for name in DATASET]

    def save() -> None:
        dataset_path.write_text(json.dumps(dataset, indent=2) + "\n")

    # The projects of the dataset whose suite was never measured
    tried = {a["name"]: a for a in attempts}
    for name in args.verify:
        entry = next((e for e in dataset if e["name"] == name), None)
        if entry is None:
            continue
        attempt = tried.get(name) or check(name, entry["source"], args.timeout, commit=entry["commit"])
        if name not in tried:
            record({**attempt, "verify": True})
        if not attempt["accepted"]:
            dataset = [e for e in dataset if e["name"] != name]
    save()

    # Repositories that were never a candidate, in a random order that the seed fixes
    pool = json.loads((ROOT / "async_2500.json").read_text())
    known = {repo_name(e["source"]) for e in candidates.values()} | {e["name"] for e in dataset}
    pool = [r for r in pool if repo_name(r["url"]) not in known]
    random.Random(args.seed).shuffle(pool)
    log(f"The dataset has {len(dataset)} projects, the target is {args.target}; {len(pool)} repositories to pick from")

    new_tries = sum(1 for a in attempts if not a.get("verify"))
    for repository in pool:
        if len(dataset) >= args.target:
            break
        name = repo_name(repository["url"])
        if name in tried:
            continue
        if new_tries >= args.max_tries:
            log(f"Stopped after {args.max_tries} repositories, see --max-tries")
            break
        new_tries += 1
        log(f"{name}: trying {repository['url']} ({len(dataset)}/{args.target} in the dataset)")
        attempt = check(name, repository["url"] + ".git", args.timeout)
        attempt["stars"] = repository["stars"]
        record(attempt)
        if attempt["accepted"]:
            dataset.append({
                "name": name, "source": repository["url"] + ".git", "commit": attempt["commit"],
                "configs": ["debug", "release"],
                "_meta": {"group": None, "stars": repository["stars"], "selected": "select_projects.py",
                          "seed": args.seed},
            })
            save()
        shutil.rmtree(WORK / name, ignore_errors=True)

    summary = {
        "seed": args.seed, "target": args.target, "dataset": [e["name"] for e in dataset],
        "accepted": [a["name"] for a in attempts if a["accepted"]],
        "discarded": {a["name"]: a["reason"] for a in attempts if not a["accepted"]},
    }
    (SELECTION / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    log(f"The dataset has {len(dataset)} projects: {', '.join(summary['dataset'])}")
    if len(dataset) < args.target:
        sys.exit(1)


if __name__ == "__main__":
    main()
