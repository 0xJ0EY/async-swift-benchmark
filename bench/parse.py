"""The results of a `swift test` run, from its console output (XCTest, Swift Testing) and Swift Testing's xUnit file.

XCTest only writes an xUnit file with `--parallel`, which we don't use, so its per-test results come from the console;
Swift Testing's console output only has display names, which aren't unique, so its per-test results come from xUnit.
"""

import re
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, field
from pathlib import Path

# `Test Case '-[VaporTests.RouteTests testGet]' passed (0.004 seconds).` on macOS,
# `Test Case 'RouteTests.testGet' passed (0.004 seconds)` on Linux
XCTEST_CASE = re.compile(
    r"^Test Case '(?:-\[(?P<cls>\S+) (?P<method>\S+)\]|(?P<lcls>[^']+)\.(?P<lmethod>[^'.]+))' "
    r"(?P<status>passed|failed|skipped) \((?P<duration>\d+(?:\.\d+)?) seconds\)"
)

# `	 Executed 526 tests, with 0 failures (0 unexpected) in 59.441 (59.508) seconds`, of a suite, the one right after
# `Test Suite 'All tests' passed` is the outermost suite of a test bundle. With skipped tests it's
# `Executed 809 tests, with 14 tests skipped and 0 failures (0 unexpected) in ...`
XCTEST_EXECUTED = re.compile(
    r"^\s*Executed (?P<count>\d+) tests?, with (?:(?P<skipped>\d+) tests? skipped and )?(?P<failures>\d+) failures? "
    r"\((?P<unexpected>\d+) unexpected\) in (?P<tests>\d+(?:\.\d+)?) \((?P<total>\d+(?:\.\d+)?)\) seconds"
)

# `Test Suite 'All tests' passed at 2026-10-29 14:08:45.566.`, the end of a test bundle
XCTEST_ALL_TESTS_DONE = re.compile(r"^Test Suite 'All tests' (?:passed|failed)")

# `􁁛  Test run with 11 tests in 2 suites passed after 1.015 seconds.`,
# `􀢄  Test run with 11 tests in 2 suites failed after 1.015 seconds with 1 issue.`
SWIFT_TESTING_RUN = re.compile(
    r"Test run with (?P<count>\d+) tests?(?: in (?P<suites>\d+) suites?)? (?P<status>passed|failed) "
    r"after (?P<duration>\d+(?:\.\d+)?) seconds(?: with (?P<issues>\d+) issues?)?"
)


@dataclass
class TestResult:
    status: str  # passed, failed or skipped
    duration_s: float


@dataclass
class RunResult:
    tests: dict[str, TestResult] = field(default_factory=dict)
    # The wall-clock time of the XCTest bundles, as XCTest reports it (the number in parentheses), together
    xctest_s: float | None = None
    xctest_failures: int = 0
    swift_testing_s: float | None = None
    swift_testing_failed: bool = False

    @property
    def suite_s(self) -> float | None:
        """The time spent running tests, without SwiftPM's start-up, the XCTest and Swift Testing runs together."""
        parts = [s for s in (self.xctest_s, self.swift_testing_s) if s is not None]
        return sum(parts) if parts else None

    @property
    def passed(self) -> int:
        return sum(1 for t in self.tests.values() if t.status == "passed")

    @property
    def failed(self) -> int:
        return sum(1 for t in self.tests.values() if t.status == "failed")

    @property
    def skipped(self) -> int:
        return sum(1 for t in self.tests.values() if t.status == "skipped")

    @property
    def any_failure(self) -> bool:
        return self.failed > 0 or self.xctest_failures > 0 or self.swift_testing_failed


def parse_console(text: str) -> RunResult:
    """`swift test` runs each test target as a bundle of its own, with its own XCTest and Swift Testing summaries, so
    the time of a run is that of all of them together, e.g. 17 bundles of swift-nio"""
    result = RunResult()

    # The summaries of the outermost suites of the bundles, and the last summary for output without `All tests`
    bundles: list[re.Match] = []
    last: re.Match | None = None
    bundle_ended = False

    for line in text.splitlines():
        if match := XCTEST_CASE.match(line):
            cls = match["cls"] or match["lcls"]
            method = match["method"] or match["lmethod"]
            result.tests[f"{cls}.{method}"] = TestResult(match["status"], float(match["duration"]))
        elif XCTEST_ALL_TESTS_DONE.match(line):
            bundle_ended = True
        elif match := XCTEST_EXECUTED.match(line):
            if bundle_ended:
                bundles.append(match)
            last = match
            bundle_ended = False
        elif match := SWIFT_TESTING_RUN.search(line):
            result.swift_testing_s = (result.swift_testing_s or 0) + float(match["duration"])
            result.swift_testing_failed = result.swift_testing_failed or match["status"] == "failed"

    summaries = bundles or ([last] if last else [])
    if summaries:
        result.xctest_s = sum(float(m["total"]) for m in summaries)
        result.xctest_failures = sum(int(m["failures"]) for m in summaries)

    return result


def parse_xunit(path: Path) -> dict[str, TestResult]:
    """The test cases of an xUnit file, by `classname.name`, e.g. `VaporTests.AsyncClientTests.testClientLogging()`."""
    tests = {}

    for case in ElementTree.parse(path).getroot().iter("testcase"):
        name = f"{case.get('classname')}.{case.get('name')}" if case.get("classname") else case.get("name")

        if case.find("failure") is not None or case.find("error") is not None:
            status = "failed"
        elif case.find("skipped") is not None:
            status = "skipped"
        else:
            status = "passed"

        tests[name] = TestResult(status, float(case.get("time", "0")))

    return tests


def parse_run(log: Path, swift_testing_xunit: Path | None = None) -> RunResult:
    result = parse_console(log.read_text(errors="replace"))

    if swift_testing_xunit and swift_testing_xunit.exists():
        try:
            swift_testing = parse_xunit(swift_testing_xunit)
        except ElementTree.ParseError:
            # Cut off when the test process crashed or was killed while writing it, so the run only has what the
            # console shows, which doesn't report it as passed
            swift_testing = {}

        for name, test in swift_testing.items():
            # Swift Testing names end in `()` and XCTest's don't, so they don't collide, but if they ever do,
            # neither result may be lost
            result.tests[name if name not in result.tests else f"{name} [swift-testing]"] = test

    return result
