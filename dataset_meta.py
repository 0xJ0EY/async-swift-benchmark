#!/usr/bin/env python3
"""The properties of each project of `dataset.json`, measured the same way for every project, from the source code of
its baseline copy (`work.noindex/<project>/baseline`, at the pinned commit), into `results/dataset-meta.json`:

- `src_loc`: non-blank lines of the `.swift` files under `Sources/`
- `adjacent_awaits`: lines with an `await` directly after a line with an `await`, in the `.swift` files under
  `Sources/`, without blank lines and `//` comments. An approximation of await-expressions that directly follow each
  other, the first candidates for a reordering
- `tests`, `async_tests`: test functions under `Tests/` (XCTest `func test…()` and Swift Testing `@Test`), and the
  ones that are `async`
- `deps`: the pins of `Package.resolved`
- `stars`: from `async_2500.json`, the snapshot of GitHub the projects were picked from

    python3 dataset_meta.py
"""

import json
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SKIP = {".build", ".git", ".swiftpm"}
# The header of a function, up to its body. A Swift Testing function may have a raw identifier as its name, e.g.
# func `Empty input throws`(), and its `@Test` attribute may be on the same line or the lines before
FUNC = re.compile(r"\bfunc\s+(?:\w+|`[^`\n]+`)[^{]*")
SWIFT_TESTING = re.compile(r"@Test\b")
XCTEST = re.compile(r"\bfunc\s+test\w*\s*\([^)]*\)[^{]*")


def test_functions(text: str) -> list[str]:
    """The headers of the test functions in a file: the `func` after each `@Test`, and XCTest's `func test…()`."""
    headers = {}
    for attribute in SWIFT_TESTING.finditer(text):
        function = FUNC.search(text, attribute.end())
        if function:
            headers[function.start()] = function.group(0)
    for function in XCTEST.finditer(text):
        headers.setdefault(function.start(), function.group(0))
    return list(headers.values())


def swift_files(root: Path):
    for directory, directories, files in os.walk(root):
        directories[:] = [d for d in directories if d not in SKIP]
        yield from (Path(directory) / f for f in files if f.endswith(".swift"))


def measure(directory: Path) -> dict:
    loc = adjacent = 0
    for path in swift_files(directory / "Sources"):
        lines = [line.strip() for line in path.read_text(errors="replace").splitlines()]
        loc += sum(1 for line in lines if line)
        code = [line for line in lines if line and not line.startswith("//")]
        adjacent += sum(1 for a, b in zip(code, code[1:]) if re.search(r"\bawait\b", a) and re.search(r"\bawait\b", b))

    tests = async_tests = 0
    for path in swift_files(directory / "Tests"):
        for header in test_functions(path.read_text(errors="replace")):
            tests += 1
            async_tests += bool(re.search(r"\basync\b", header))

    resolved = directory / "Package.resolved"
    deps = len(json.loads(resolved.read_text()).get("pins", [])) if resolved.exists() else 0

    return {"src_loc": loc, "adjacent_awaits": adjacent, "tests": tests, "async_tests": async_tests, "deps": deps}


def main() -> None:
    dataset = json.loads((ROOT / "dataset.json").read_text())
    stars = {r["url"].lower(): r["stars"] for r in json.loads((ROOT / "async_2500.json").read_text())}
    out = {}
    for entry in dataset:
        directory = ROOT / "work.noindex" / entry["name"] / "baseline"
        if not directory.exists():
            print(f"{entry['name']}: no baseline copy, run the triage first")
            continue
        meta = measure(directory)
        meta["group"] = entry.get("_meta", {}).get("group")
        meta["stars"] = stars.get(entry["source"].removesuffix(".git").lower(), entry.get("_meta", {}).get("stars"))
        out[entry["name"]] = meta
        print(entry["name"], meta)
    (ROOT / "results" / "dataset-meta.json").write_text(json.dumps(out, indent=2) + "\n")


if __name__ == "__main__":
    main()
