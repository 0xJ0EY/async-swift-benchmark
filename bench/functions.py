"""The function bodies that a transformation changed, from its diff and the original sources.

The transformation only moves and splits statements inside a function body, so each changed line belongs to one
body: a `func`, `init`, `deinit` or `subscript`, an accessor (`get`, `set`, `willSet`, `didSet`), a computed property,
or the top-level code of a file. A light scanner of the Swift source finds these bodies by their braces, skipping
comments and string literals, and every changed line counts towards the innermost body around it. A closure counts
towards the function it is in.

`reordered_awaits` counts the `async let` bindings that the diff adds (net, per file): each reordering of an
await-expression introduces one, e.g. `async let userT0 = services.get("user")`.
"""

import re
from dataclasses import dataclass
from pathlib import Path

# A declaration with a body, not a call such as `self.init(...)` or `super.init()`
_DECLARATION = re.compile(r"(?<![.\w])(?:func\s+(?P<func>`[^`]+`|[^\s(<]+)|(?P<init>init)\s*[?!]?\s*[(<]|(?P<deinit>deinit)\b"
                          r"|(?P<subscript>subscript)\s*[(<])")
_ACCESSOR = re.compile(r"^(?:(?:mutating|nonmutating|private|fileprivate|internal|public|package)\s+)*"
                       r"(?P<accessor>get|set|willSet|didSet|_read|_modify)\b[^{}]*$")
_COMPUTED = re.compile(r"(?<![.\w])var\s+(?P<var>\w+)\s*:[^=]*$")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_ASYNC_LET = re.compile(r"^\s*async\s+let\b")


@dataclass(frozen=True)
class Body:
    name: str
    first: int  # the line of its `{`
    last: int  # the line of its `}`


def _body_name(header: str) -> str | None:
    """The name of the function-like declaration that ends in `header`, right before its `{`, if it is one."""
    text = " ".join(header.split())
    accessor = _ACCESSOR.match(text)
    if accessor:
        return accessor.group("accessor")
    matches = list(_DECLARATION.finditer(text))
    if matches:
        match = matches[-1]
        return next(f"{key} {value}" if key == "func" else key
                    for key, value in match.groupdict().items() if value)
    # Only the last `var` of the header can be the property of this body
    last_var = max((m.start() for m in re.finditer(r"(?<![.\w])var\b", text)), default=None)
    computed = _COMPUTED.match(text, last_var) if last_var is not None else None
    if computed:
        return f"var {computed.group('var')}"
    return None


class _Scanner:
    """Finds the braces of the code of a Swift file, outside comments and string literals."""

    def __init__(self, source: str) -> None:
        self.s, self.i, self.line = source, 0, 1
        self.bodies: list[Body] = []

    def peek(self, text: str) -> bool:
        return self.s.startswith(text, self.i)

    def advance(self, count: int = 1) -> None:
        for _ in range(count):
            if self.i < len(self.s):
                if self.s[self.i] == "\n":
                    self.line += 1
                self.i += 1

    def skip_comment(self) -> bool:
        if self.peek("//"):
            while self.i < len(self.s) and self.s[self.i] != "\n":
                self.advance()
            return True
        if self.peek("/*"):
            depth = 0
            while self.i < len(self.s):
                if self.peek("/*"):
                    depth += 1
                    self.advance(2)
                elif self.peek("*/"):
                    depth -= 1
                    self.advance(2)
                    if depth == 0:
                        break
                else:
                    self.advance()
            return True
        return False

    def skip_string(self) -> bool:
        """Skips a string literal, with its interpolations, if one starts here."""
        start = self.i
        hashes = 0
        while start + hashes < len(self.s) and self.s[start + hashes] == "#":
            hashes += 1
        if not self.s.startswith('"', start + hashes):
            return False
        multiline = self.s.startswith('"""', start + hashes)
        quote = '"""' if multiline else '"'
        closing = quote + "#" * hashes
        interpolation = "\\" + "#" * hashes + "("
        escape = "\\" + "#" * hashes
        self.advance(hashes + len(quote))
        while self.i < len(self.s):
            if self.peek(closing):
                self.advance(len(closing))
                return True
            if self.peek(interpolation):
                self.advance(len(interpolation))
                self.code(until=")")
                continue
            if self.peek(escape):
                self.advance(len(escape) + 1)
                continue
            if not multiline and self.s[self.i] == "\n":
                return True  # an unterminated literal, don't scan the rest of the file as a string
            self.advance()
        return True

    def code(self, until: str | None = None, header_start: int | None = None) -> None:
        """Scans code up to the `until` that closes it (`}` of a block, `)` of an interpolation), or the end."""
        header = self.i if header_start is None else header_start
        parens = 0
        while self.i < len(self.s):
            if self.skip_comment() or self.skip_string():
                continue
            char = self.s[self.i]
            if until == ")" and char == ")" and parens == 0:
                self.advance()
                return
            if char == "(":
                parens += 1
            elif char == ")":
                parens -= 1
            elif char == "{":
                name = _body_name(_strip(self.s[header:self.i]))
                first = self.line
                self.advance()
                self.code(until="}")
                if name:
                    self.bodies.append(Body(name, first, self.line))
                header = self.i
                continue
            elif char == "}" and until == "}":
                self.advance()
                return
            elif char == ";":
                header = self.i + 1
            self.advance()


def _strip(header: str) -> str:
    """The header without comments, attributes keep their place, e.g. `@MainActor func f()`."""
    header = re.sub(r"//[^\n]*", "", header)
    return re.sub(r"/\*.*?\*/", "", header, flags=re.S)


def bodies(source: str) -> list[Body]:
    scanner = _Scanner(source)
    scanner.code()
    return scanner.bodies


def changed_lines(diff: str) -> dict[str, set[int]]:
    """Per file, the lines of the original that the diff changes. An added line counts as the line before it."""
    changed: dict[str, set[int]] = {}
    path, old = None, 0
    for line in diff.splitlines():
        if line.startswith("--- "):
            path = line[6:] if line.startswith("--- a/") else None
            continue
        if line.startswith("+++ "):
            continue
        hunk = _HUNK.match(line)
        if hunk:
            old = int(hunk.group(1))
            continue
        if path is None or not line or line.startswith("\\"):
            continue
        if line[0] == "-":
            changed.setdefault(path, set()).add(old)
            old += 1
        elif line[0] == "+":
            changed.setdefault(path, set()).add(max(old - 1, 1))
        else:
            old += 1
    return changed


def changed_spans(diff: str) -> dict[str, set[tuple[int, int]]]:
    """Per file, where the diff changes the original: a removed line `n` as `(n, n)`, and an inserted line between the
    lines `n` and `n + 1` of the original as `(n, n + 1)`. The body of an insertion is the innermost body around both
    of its neighbours: a line inserted right after the `}` of a nested function belongs to the function around it, not
    to the nested one, which the line before it alone would suggest."""
    spans: dict[str, set[tuple[int, int]]] = {}
    path, old = None, 0
    for line in diff.splitlines():
        if line.startswith("--- "):
            path = line[6:] if line.startswith("--- a/") else None
            continue
        if line.startswith("+++ "):
            continue
        hunk = _HUNK.match(line)
        if hunk:
            old = int(hunk.group(1))
            continue
        if path is None or not line or line.startswith("\\"):
            continue
        if line[0] == "-":
            spans.setdefault(path, set()).add((old, old))
            old += 1
        elif line[0] == "+":
            spans.setdefault(path, set()).add((old - 1, old))
        else:
            old += 1
    return spans


def reordered_awaits(diff: str) -> int:
    """The `async let` bindings the diff adds, net of the ones it removes."""
    added = sum(1 for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++")
                and _ASYNC_LET.match(line[1:]))
    removed = sum(1 for line in diff.splitlines() if line.startswith("-") and not line.startswith("---")
                  and _ASYNC_LET.match(line[1:]))
    return max(added - removed, 0)


def changed_functions(diff: str, original: Path) -> dict:
    """The function bodies of the original sources in `original` that the diff changes, and the reordered awaits."""
    functions: set[str] = set()
    for path, spans in changed_spans(diff).items():
        file = original / path
        if not file.exists():
            continue
        found = bodies(file.read_text(errors="replace"))
        for first, last in spans:
            around = [b for b in found if b.first <= first and last <= b.last]
            if around:
                body = min(around, key=lambda b: b.last - b.first)
                functions.add(f"{path}:{body.first} {body.name}")
            else:
                functions.add(f"{path}: top-level code")
    return {
        "changed_functions": len(functions),
        "reordered_awaits": reordered_awaits(diff),
        "functions": sorted(functions),
    }
