import tempfile
import unittest
from pathlib import Path

from bench import functions

SOURCE = '''import Foundation

struct Services {
    var base: String

    // A comment with a brace {
    var label: String {
        "services \\(base) {"
    }

    init(base: String) {
        self.base = base
    }

    func dashboard() async throws -> Int {
        let user = try await get("user")
        let orders = try await get("orders")
        let text = """
        multi { line
        """
        return user + orders + [1].map { $0 }.count
    }

    func profile(
        id: Int
    ) async throws -> Int {
        func local() -> Int { 1 }
        let user = try await get("user/\\(id)")
        return user + local()
    }

    var cached: Int = 0 {
        didSet { print(cached) }
    }

    func get(_ path: String) async throws -> Int { 1 }
}
'''

DIFF = '''diff --git a/Sources/S.swift b/Sources/S.swift
--- a/Sources/S.swift
+++ b/Sources/S.swift
@@ -15,8 +15,10 @@ struct Services {
     func dashboard() async throws -> Int {
-        let user = try await get("user")
-        let orders = try await get("orders")
+        async let userT0 = get("user")
+        async let ordersT1 = get("orders")
         let text = """
         multi { line
         """
+        let orders = try await ordersT1
+        let user = try await userT0
         return user + orders + [1].map { $0 }.count
@@ -27,3 +29,4 @@ struct Services {
         func local() -> Int { 1 }
-        let user = try await get("user/\\(id)")
+        async let userT0 = get("user/\\(id)")
+        let user = try await userT0
         return user + local()
'''


class FunctionsTest(unittest.TestCase):
    def test_bodies(self):
        names = {(b.name, b.first, b.last) for b in functions.bodies(SOURCE)}
        self.assertIn(("var label", 7, 9), names)
        self.assertIn(("init", 11, 13), names)
        self.assertIn(("func dashboard", 15, 22), names)
        self.assertIn(("func profile", 26, 30), names)
        self.assertIn(("func local", 27, 27), names)
        self.assertIn(("didSet", 33, 33), names)
        self.assertNotIn("var cached", {n for n, _, _ in names})
        self.assertIn(("func get", 36, 36), names)

    def test_changed_lines(self):
        self.assertEqual(functions.changed_lines(DIFF), {"Sources/S.swift": {16, 17, 20, 28}})

    def test_changed_functions(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "Sources").mkdir()
            (Path(directory) / "Sources" / "S.swift").write_text(SOURCE)
            result = functions.changed_functions(DIFF, Path(directory))
        self.assertEqual(result["changed_functions"], 2)
        self.assertEqual(result["reordered_awaits"], 3)
        self.assertEqual(result["functions"], ["Sources/S.swift:15 func dashboard", "Sources/S.swift:26 func profile"])

    def test_insertion_after_a_nested_function(self):
        # The `async let` comes right after the `}` of the nested `accumulate`, but belongs to `run`
        source = ("func run() async {\n"
                  "    func accumulate() {\n"
                  "        total += 1\n"
                  "    }\n"
                  "\n"
                  "    let x = await load()\n"
                  "}\n")
        diff = ("--- a/Sources/R.swift\n+++ b/Sources/R.swift\n"
                "@@ -3,4 +3,5 @@\n"
                "         total += 1\n"
                "     }\n"
                "+    async let xT0 = load()\n"
                " \n"
                "-    let x = await load()\n"
                "+    let x = await xT0\n")
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "Sources").mkdir()
            (Path(directory) / "Sources" / "R.swift").write_text(source)
            result = functions.changed_functions(diff, Path(directory))
        self.assertEqual(result["functions"], ["Sources/R.swift:1 func run"])

    def test_self_init_is_not_a_declaration(self):
        source = "convenience init() {\n    self.init(x: 1)\n    if flag {\n        go()\n    }\n}\n"
        self.assertEqual([(b.name, b.first, b.last) for b in functions.bodies(source)], [("init", 1, 6)])


if __name__ == "__main__":
    unittest.main()
