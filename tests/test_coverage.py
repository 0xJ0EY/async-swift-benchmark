import unittest

from bench.coverage import changed_lines, executed, runs_changed_code

# The rewrite of swift-sdk's `handleIncomingRequest`, with git's context lines around the change
DIFF = """\
diff --git a/Sources/MCP/Client/Client.swift b/Sources/MCP/Client/Client.swift
index bf07d09..a606a92 100644
--- a/Sources/MCP/Client/Client.swift
+++ b/Sources/MCP/Client/Client.swift
@@ -1000,10 +1000,11 @@ public actor Client {
             metadata: ["method": "\\(request.method)", "id": "\\(request.id)"])
 
         guard let handler = methodHandlers[request.method] else {
-            await logger?.warning(
+            async let warningT0 = logger?.warning(
                 "No handler registered for method",
                 metadata: ["method": "\\(request.method)"])
             let error = MCPError.methodNotFound("Unknown method: \\(request.method)")
+            await warningT0
             let response = AnyMethod.response(id: request.id, error: error)
             do {
                 try await send(response)
diff --git a/Sources/New.swift b/Sources/New.swift
new file mode 100644
--- /dev/null
+++ b/Sources/New.swift
@@ -0,0 +1,2 @@
+let x = 1
"""

PATH = "Sources/MCP/Client/Client.swift"


def export(segments: list[list], path: str = "/repo/" + PATH) -> dict:
    """An `llvm-cov export` of a single file with the given segments"""
    return {"data": [{"files": [{"filename": path, "segments": segments}]}]}


# The function runs from line 997, its `guard` from 1002, and the `else` branch from 1003: `[line, column, count, has
# count, region entry, gap region]`
def segments(function: int, branch: int) -> list[list]:
    return [
        [997, 77, function, True, True, False],
        [1002, 9, function, True, True, False],
        [1003, 13, branch, True, True, False],
        [1012, 10, function, True, False, False],
    ]


class ChangedLinesTests(unittest.TestCase):
    def test_only_the_changed_lines_not_the_context(self):
        # The changed `await logger?.warning(` and the line the inserted `await warningT0` comes before, not the
        # `guard` or the other context lines; a new file has no original lines
        self.assertEqual(changed_lines(DIFF), {PATH: {1003, 1007}})


class ExecutedTests(unittest.TestCase):
    def test_a_line_where_a_region_that_ran_starts(self):
        self.assertTrue(executed(segments(function=5, branch=2), 1003))

    def test_a_line_in_a_branch_that_didnt_run(self):
        self.assertFalse(executed(segments(function=5, branch=0), 1003))
        self.assertFalse(executed(segments(function=5, branch=0), 1007))

    def test_a_line_inside_a_region_that_ran(self):
        # No region starts on line 1007, so it counts as the region it's in, the `else` branch
        self.assertTrue(executed(segments(function=5, branch=2), 1007))


class RunsChangedCodeTests(unittest.TestCase):
    changed = {PATH: {1003, 1007}}

    def test_a_test_that_takes_the_changed_branch(self):
        self.assertTrue(runs_changed_code(export(segments(function=5, branch=1)), self.changed))

    def test_a_test_that_runs_the_function_but_not_the_changed_branch(self):
        self.assertFalse(runs_changed_code(export(segments(function=5, branch=0)), self.changed))

    def test_a_file_of_another_name(self):
        other = export(segments(function=5, branch=1), path="/repo/Sources/MCP/Client/Client2.swift")
        self.assertFalse(runs_changed_code(other, self.changed))


if __name__ == "__main__":
    unittest.main()
