"""The tests that run the code the transformation changed, from code coverage of the original project.

A test runs the transformation when it executes a line the transformation changed, not only the function it's in, as a
test may take a branch of it that the transformation didn't change, e.g. `guard ... else { <changed> }`. The original project is built once more
with coverage, in a build directory of its own so the measured builds stay as they are. Each test suite runs on its own,
and in the suites that run a changed function, each of their tests, so only those are run one by one.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

from . import log
from .runner import output, timed

# A test as `swift test list` names it, in a suite, `MCPTests.ClientTests/testPing()`, or a function of Swift Testing that
# isn't in a type, `imsgTests.accountLocalEmitsJsonArray()`, which is in the suite of its module
TEST_NAME = re.compile(r"^(?P<suite>[^/\s]+)/(?P<test>.+)$")
TOP_LEVEL_TEST = re.compile(r"^(?P<module>[A-Za-z_][A-Za-z0-9_]*)\.(?P<test>[^/\s]+\(.*\))$")


def changed_lines(diff: str) -> dict[str, set[int]]:
    """The lines of the original files that a diff changes, by their path in the package, `Sources/A/B.swift`: a removed
    or changed line, and for an insertion the line it comes before, but not the context lines around them."""
    lines: dict[str, set[int]] = {}
    path = None
    old = 0
    replacing = False

    for line in diff.splitlines():
        if line.startswith("--- "):
            path = line[len("--- a/"):].strip() if line.startswith("--- a/") else None
        elif line.startswith("+++ "):
            continue
        elif match := re.match(r"^@@ -(\d+)(?:,\d+)? ", line):
            old = int(match[1])
            replacing = False
        elif path is None or line.startswith("\\"):
            # Not a line of the file, `\ No newline at end of file`
            continue
        elif line.startswith("-"):
            lines.setdefault(path, set()).add(old)
            old += 1
            replacing = True
        elif line.startswith("+"):
            # The lines that replace removed ones are where those were, an insertion is before the next original line
            if not replacing:
                lines.setdefault(path, set()).add(old)
        else:
            old += 1
            replacing = False

    return lines


def executed(segments: list[list], line: int) -> bool:
    """Whether a line ran, from the segments of its file in an `llvm-cov export`, `[line, column, count, has count,
    region entry, gap region]`, as `llvm-cov` counts it: by the regions that start on the line, or else by the region it
    is in, the last segment before it"""
    starts = [s for s in segments if s[0] == line and s[3] and s[4] and not s[5]]
    if starts:
        return max(s[2] for s in starts) > 0

    wrapped = None
    for segment in segments:
        if (segment[0], segment[1]) >= (line, 0):
            break
        wrapped = segment

    return wrapped is not None and wrapped[3] and not wrapped[5] and wrapped[2] > 0


def runs_changed_code(export: dict, changed: dict[str, set[int]]) -> bool:
    """Whether a coverage export, of `llvm-cov export`, ran a line the transformation changed."""
    for data in export.get("data", []):
        for file in data.get("files", []):
            for path, lines in changed.items():
                if file["filename"].endswith("/" + path) and any(executed(file["segments"], line) for line in lines):
                    return True

    return False


def list_tests(directory: Path, scratch: Path) -> list[str]:
    text = output(["swift", "test", "list", "--skip-build", "--scratch-path", str(scratch)], cwd=directory)
    return [line.strip() for line in text.splitlines() if TEST_NAME.match(line.strip()) or TOP_LEVEL_TEST.match(line.strip())]


class Selection:
    """Tests to run on their own: a suite or a test, by the filter of `swift test` and, to run its test bundle directly,
    the module it's in, and either a filter of Swift Testing or a selector of XCTest, `Module.Class/testMethod`"""

    def __init__(self, module: str, pattern: str, xctest: str | None):
        self.module, self.pattern, self.xctest = module, pattern, xctest


def _groups(tests: list[str]) -> dict[str, tuple[Selection, list[tuple[str, Selection]]]]:
    """The tests by their suite, with the selection of the suite and, per test, its name in the runs, `Suite.test()`,
    and its selection. Swift Testing's identifier goes on after the name, with where the test is, so a name ends at a
    `/`. A test of XCTest is a method, `testPing`, one of Swift Testing a function, `testPing()`"""
    groups: dict[str, tuple[Selection, list[tuple[str, Selection]]]] = {}

    for name in tests:
        if match := TEST_NAME.match(name):
            suite, test = match["suite"], match["test"]
            module = suite.split(".")[0]
            xctest = "(" not in test
            selection = Selection(module, f"^{re.escape(suite)}/", suite if xctest else None)
            entry = (f"{suite}.{test}", Selection(module, f"^{re.escape(suite)}/{re.escape(test)}(?:$|/)",
                                                  f"{suite}/{test}" if xctest else None))
        else:
            match = TOP_LEVEL_TEST.match(name)
            suite, test = match["module"], match["test"]
            module = suite
            # The functions of the module that aren't in a type: a name right before `(`, unlike `Suite/`
            selection = Selection(module, f"^{re.escape(suite)}\\.[^/(]+\\(", None)
            entry = (f"{suite}.{test}", Selection(module, f"^{re.escape(suite)}\\.{re.escape(test)}(?:$|/)", None))
            suite = f"{suite} (functions)"

        groups.setdefault(suite, (selection, []))[1].append(entry)

    return groups


def _export(profile: Path, binaries: list[Path], sources: list[str]) -> dict | None:
    """The coverage of the changed files, `sources`, as all of them can be hundreds of megabytes, e.g. 533 MB of kwwk"""
    objects = [str(binaries[0])] + [arg for binary in binaries[1:] for arg in ("-object", str(binary))]
    result = subprocess.run(
        ["xcrun", "llvm-cov", "export", f"-instr-profile={profile}", "-skip-functions", *objects, *sources],
        capture_output=True, text=True,
    )

    return json.loads(result.stdout) if result.returncode == 0 and result.stdout else None


def _run_bundle(
    directory: Path, products: Path, selection: Selection, env: dict, log_path: Path, timeout: float, sources: list[str]
) -> dict | None:
    """The coverage of a selection by running only its test bundle, without `swift test`, which plans the package and
    starts every bundle each time, some 20 s a run with kwwk's 6, rather than 1 s. Nil when it gives no coverage"""
    bundle = products / f"{selection.module}.xctest"
    binary = bundle / "Contents" / "MacOS" / selection.module
    if not binary.exists():
        return None

    profiles = products / "coverage-profiles"
    if profiles.exists():
        shutil.rmtree(profiles)
    profiles.mkdir()

    # Where `swift test` finds XCTest and its tools, and where each process writes its profile
    platform = Path(output(["xcrun", "--show-sdk-platform-path"])) / "Developer"
    toolchain = Path(output(["xcrun", "--find", "swift"])).parent.parent
    run_env = {
        **env,
        "LLVM_PROFILE_FILE": str(profiles / "%p.profraw"),
        "DYLD_FRAMEWORK_PATH": str(platform / "Library" / "Frameworks"),
        "DYLD_LIBRARY_PATH": str(platform / "usr" / "lib"),
    }

    if selection.xctest:
        command = ["xcrun", "xctest", "-XCTest", selection.xctest, str(bundle)]
    else:
        helper = toolchain / "libexec" / "swift" / "pm" / "swiftpm-testing-helper"
        command = [str(helper), "--test-bundle-path", str(binary), "--testing-library", "swift-testing",
                   "--filter", selection.pattern]

    timed(command, cwd=directory, env=run_env, log=log_path, timeout=timeout)

    raw = sorted(profiles.glob("*.profraw"))
    if not raw:
        return None

    merged = profiles / "merged.profdata"
    if subprocess.run(["xcrun", "llvm-profdata", "merge", "-sparse", *map(str, raw), "-o", str(merged)],
                      capture_output=True).returncode != 0:
        return None

    return _export(merged, [binary], sources)


def _run(
    directory: Path, scratch: Path, codecov: Path, pattern: str, env: dict, log_path: Path, timeout: float, sources: list[str]
) -> dict | None:
    """The coverage of the tests a filter selects, nil when the run didn't give any, e.g. it crashed. `swift test` merges
    every profile in the coverage directory, so the ones of earlier runs are removed first."""
    if codecov.exists():
        shutil.rmtree(codecov)

    timed(
        ["swift", "test", "--skip-build", "--enable-code-coverage", "--no-parallel", "--scratch-path", str(scratch),
         "--filter", pattern],
        cwd=directory, env=env, log=log_path, timeout=timeout,
    )

    # The export of `swift test` only has the code of one of the test bundles, so with several, e.g. `KasetTests` and
    # `APIExplorerTests`, the code the others test isn't in it. The profile has the runs of all of them
    profile = codecov / "default.profdata"
    binaries = sorted((codecov.parent).glob("*.xctest/Contents/MacOS/*"))
    if not profile.exists() or not binaries:
        return None

    return _export(profile, binaries, sources)


def covering_tests(directory: Path, diff: str, work: Path, logs: Path, env: dict, timeout: float) -> dict:
    """The tests that run a changed function, by the names the runs report them by, `MCPTests.ClientTests.testPing()`,
    and the suites and tests whose run gave no coverage, which count as covering it, as it isn't known."""
    changed = changed_lines(diff)
    scratch = work / "coverage-build"
    logs.mkdir(parents=True, exist_ok=True)

    log(f"  building {directory.name} with coverage")
    build = timed(["swift", "build", "--build-tests", "--enable-code-coverage", "--scratch-path", str(scratch)],
                  cwd=directory, log=logs / "build.log")
    if not build.ok:
        raise RuntimeError(f"building with coverage failed, see {logs / 'build.log'}")

    codecov = Path(output(["swift", "test", "--show-codecov-path", "--scratch-path", str(scratch)], cwd=directory)).parent
    tests = list_tests(directory, scratch)

    suites = _groups(tests)
    sources = [str(directory / path) for path in sorted(changed)]

    covering: list[str] = []
    unknown: list[str] = []

    products = codecov.parent

    # Its test bundle on its own, or else with `swift test`
    def coverage_of(selection: Selection, log_path: Path) -> dict | None:
        export = _run_bundle(directory, products, selection, env, log_path, timeout, sources)
        if export is None:
            export = _run(directory, scratch, codecov, selection.pattern, env, log_path, timeout, sources)
        return export

    for index, (suite, (selection, entries)) in enumerate(sorted(suites.items())):
        log(f"  coverage of suite {index + 1}/{len(suites)}: {suite} ({len(entries)} tests)")
        export = coverage_of(selection, logs / f"suite-{index}.log")

        if export is None:
            unknown.append(suite)
            covering += [name for name, _ in entries]
            continue

        if not runs_changed_code(export, changed):
            continue

        for name, test_selection in entries:
            export = coverage_of(test_selection, logs / f"test-{index}.log")

            if export is None:
                unknown.append(name)
                covering.append(name)
            elif runs_changed_code(export, changed):
                covering.append(name)

    return {
        "changed_lines": {path: sorted(lines) for path, lines in sorted(changed.items())},
        "tests": len(tests),
        "suites": len(suites),
        "covering": sorted(covering),
        "unknown": unknown,
    }
