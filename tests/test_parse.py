import tempfile
import unittest
from pathlib import Path

from bench.parse import parse_console, parse_run, parse_xunit

FIXTURES = Path(__file__).parent / "fixtures"


class ConsoleTests(unittest.TestCase):
    def test_passing_run(self):
        # An excerpt of a real Vapor run: the start and end of XCTest's output, then Swift Testing's
        result = parse_console((FIXTURES / "console-pass.txt").read_text())

        self.assertEqual(result.xctest_s, 59.510)
        self.assertEqual(result.xctest_failures, 0)
        self.assertEqual(result.swift_testing_s, 1.015)
        self.assertFalse(result.swift_testing_failed)
        self.assertAlmostEqual(result.suite_s, 60.525)

        self.assertEqual(result.passed, 8)
        self.assertEqual(result.failed, 0)
        self.assertEqual(result.tests["VaporTests.ApplicationCreationTests.testCreateAsyncCustomLogger"].duration_s, 0.006)
        self.assertEqual(result.tests["VaporTests.WebSocketTests.testWebSocketServer"].status, "passed")
        self.assertFalse(result.any_failure)

    def test_failing_run(self):
        result = parse_console((FIXTURES / "console-fail.txt").read_text())

        self.assertEqual(result.tests["VaporTests.RouteTests.testGet"].status, "passed")
        self.assertEqual(result.tests["VaporTests.RouteTests.testPost"].status, "failed")
        self.assertEqual(result.tests["VaporTests.RouteTests.testPost"].duration_s, 0.034)
        self.assertEqual(result.tests["VaporTests.RouteTests.testSkipped"].status, "skipped")
        self.assertEqual((result.passed, result.failed, result.skipped), (1, 1, 1))

        # The outermost suite ("All tests") is the last summary
        self.assertEqual(result.xctest_s, 0.049)
        self.assertEqual(result.xctest_failures, 1)
        self.assertEqual(result.swift_testing_s, 0.250)
        self.assertTrue(result.swift_testing_failed)
        self.assertTrue(result.any_failure)

    def test_bundles_add_up(self):
        # `swift test` runs each test target as its own bundle, each with its own summaries, so they add up
        text = "\n".join([
            "Test Suite 'All tests' started at 2026-11-03 00:07:22.204.",
            "\t Executed 12 tests, with 0 failures (0 unexpected) in 0.002 (0.003) seconds",
            "Test Suite 'All tests' passed at 2026-11-03 00:07:22.272.",
            "\t Executed 12 tests, with 0 failures (0 unexpected) in 2.000 (2.500) seconds",
            "\u0001  Test run with 52 tests in 5 suites passed after 10.011 seconds.",
            "Test Suite 'All tests' started at 2026-11-03 00:07:23.242.",
            "\t Executed 3 tests, with 1 failure (0 unexpected) in 1.000 (1.200) seconds",
            "Test Suite 'All tests' failed at 2026-11-03 00:07:23.299.",
            "\t Executed 3 tests, with 1 failure (0 unexpected) in 1.000 (1.250) seconds",
            "\u0001  Test run with 0 tests in 0 suites passed after 0.001 seconds.",
        ])

        result = parse_console(text)

        self.assertAlmostEqual(result.xctest_s, 3.750)
        self.assertEqual(result.xctest_failures, 1)
        self.assertAlmostEqual(result.swift_testing_s, 10.012)
        self.assertFalse(result.swift_testing_failed)

    def test_skipped_tests_in_the_summary(self):
        # XCTest words the summary differently when it skipped tests, which must still count
        text = "\n".join([
            "Test Suite 'All tests' passed at 2026-11-03 15:55:41.807.",
            "\t Executed 809 tests, with 14 tests skipped and 0 failures (0 unexpected) in 141.006 (141.141) seconds",
            "Test Suite 'All tests' passed at 2026-11-03 15:55:44.840.",
            "\t Executed 20 tests, with 1 test skipped and 1 failure (0 unexpected) in 2.876 (2.880) seconds",
        ])

        result = parse_console(text)

        self.assertAlmostEqual(result.xctest_s, 144.021)
        self.assertEqual(result.xctest_failures, 1)

    def test_linux_format(self):
        result = parse_console("Test Case 'RouteTests.testGet' passed (0.004 seconds)\n")

        self.assertEqual(result.tests["RouteTests.testGet"].duration_s, 0.004)

    def test_no_tests(self):
        result = parse_console("Building for debugging...\nerror: fatalError\n")

        self.assertEqual(result.tests, {})
        self.assertIsNone(result.suite_s)


class XUnitTests(unittest.TestCase):
    def test_swift_testing_xunit(self):
        tests = parse_xunit(FIXTURES / "swift-testing.xml")

        self.assertEqual(len(tests), 9)
        self.assertEqual(tests["VaporTests.AsyncClientTests.testClientTimeout()"].duration_s, 1.006196458)
        self.assertTrue(all(t.status == "passed" for t in tests.values()))

    def test_failures_and_skips(self):
        tests = parse_xunit(FIXTURES / "swift-testing-fail.xml")

        self.assertEqual(tests["VaporTests.AsyncClientTests.testClientContent()"].status, "failed")
        self.assertEqual(tests["VaporTests.AsyncClientTests.testClientLogging()"].status, "passed")
        self.assertEqual(tests["VaporTests.AsyncClientTests.testDisabled()"].status, "skipped")

    def test_run_combines_console_and_xunit(self):
        result = parse_run(FIXTURES / "console-pass.txt", FIXTURES / "swift-testing.xml")

        self.assertEqual(len(result.tests), 8 + 9)
        self.assertIn("VaporTests.AsyncClientTests.testClientLogging()", result.tests)

    def test_run_without_xunit(self):
        result = parse_run(FIXTURES / "console-pass.txt", FIXTURES / "missing.xml")

        self.assertEqual(len(result.tests), 8)

    def test_run_with_truncated_xunit(self):
        with tempfile.TemporaryDirectory() as directory:
            xunit = Path(directory) / "cut.xml"
            xunit.write_text('<?xml version="1.0" encoding="UTF-8"?>\n<testsuites>\n')

            result = parse_run(FIXTURES / "console-pass.txt", xunit)

        self.assertEqual(len(result.tests), 8)


if __name__ == "__main__":
    unittest.main()
