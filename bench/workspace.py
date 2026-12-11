"""The working copies of the projects, one per variant, each with its own `.build`, and the build of the tool."""

import hashlib
import json
import shutil
from pathlib import Path

from . import log
from .config import Project
from .runner import output, timed

ROOT = Path(__file__).resolve().parent.parent
# Spotlight skips directories ending in `.noindex`, so it doesn't index the builds while tests run
WORK = ROOT / "work.noindex"

TOOL_PRODUCT = "async-swift"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(1 << 20), b""):
            digest.update(chunk)

    return digest.hexdigest()


def build_tool(source: Path, log_path: Path) -> dict:
    """Builds the tool in release, as it would be used, and identifies the exact binary that is benchmarked."""
    log(f"Building {TOOL_PRODUCT} (release) from {source}")
    timing = timed(["swift", "build", "-c", "release", "--product", TOOL_PRODUCT], cwd=source, log=log_path)
    if not timing.ok:
        raise RuntimeError(f"building {TOOL_PRODUCT} failed, see {log_path}")

    binary = Path(output(["swift", "build", "-c", "release", "--show-bin-path"], cwd=source)) / TOOL_PRODUCT

    return {
        "source": str(source.resolve()),
        "binary": str(binary),
        "binary_sha256": sha256(binary),
        "commit": output(["git", "rev-parse", "HEAD"], cwd=source, check=False) or None,
        # Uncommitted changes, so the commit alone doesn't identify the source
        "dirty": bool(output(["git", "status", "--porcelain", "--untracked-files=no"], cwd=source, check=False)),
    }


def variant_dir(project: Project, variant: str) -> Path:
    return WORK / project.name / variant


def reset_sources(directory: Path) -> None:
    """Restores the tracked files and removes untracked ones, ignored files such as `.build` and `Package.resolved`
    stay, so nothing has to be resolved or rebuilt from scratch."""
    output(["git", "checkout", "--quiet", "--", "."], cwd=directory)
    output(["git", "clean", "-fdq"], cwd=directory)


def diff(directory: Path) -> str:
    return output(["git", "diff", "--no-color", "--no-ext-diff"], cwd=directory) + "\n"


def changed_files(directory: Path) -> list[str]:
    return [line for line in output(["git", "diff", "--name-only"], cwd=directory).splitlines() if line]


def _pins(directory: Path) -> list | None:
    resolved = directory / "Package.resolved"
    if not resolved.exists():
        return None

    pins = json.loads(resolved.read_text()).get("pins", [])
    return sorted(pins, key=lambda pin: pin.get("identity", pin.get("package", "")))


def prepare(project: Project, variants: list[str], log_dir: Path) -> str:
    """Clones a working copy per variant at the project's commit with the same resolved dependencies, and returns the
    full commit hash. Existing working copies are reused (with their builds) when they are at the same commit."""
    commits = set()

    for variant in variants:
        directory = variant_dir(project, variant)

        if not (directory / ".git").exists():
            log(f"{project.name}: cloning {variant}")
            directory.parent.mkdir(parents=True, exist_ok=True)
            output(["git", "clone", "--quiet", project.source, str(directory)])

        # `--verify --quiet` prints nothing for a commit the copy doesn't have yet, e.g. one newer than the clone, where
        # a plain `rev-parse` would print the argument itself and the fetch below would be skipped
        wanted = output(["git", "rev-parse", "--verify", "--quiet", f"{project.commit}^{{commit}}"], cwd=directory, check=False)
        if not wanted:
            output(["git", "fetch", "--quiet", "origin"], cwd=directory)
            wanted = output(["git", "rev-parse", f"{project.commit}^{{commit}}"], cwd=directory)

        if output(["git", "rev-parse", "HEAD"], cwd=directory) != wanted:
            output(["git", "checkout", "--quiet", "--force", "--detach", wanted], cwd=directory)

        # Sources of the baseline must be the original ones, those of the transformed copy are reset by `transform`
        if variant != "transformed":
            reset_sources(directory)

        commits.add(wanted)

    # The first variant (the baseline) resolves the dependencies, the others use its pins, so all variants test against
    # the same versions, even when `Package.resolved` isn't part of the project
    first = variant_dir(project, variants[0])
    for index, variant in enumerate(variants):
        directory = variant_dir(project, variant)
        if index > 0 and (first / "Package.resolved").exists():
            shutil.copyfile(first / "Package.resolved", directory / "Package.resolved")

        log(f"{project.name}: resolving dependencies of {variant}")
        timing = timed(["swift", "package", "resolve"], cwd=directory, log=log_dir / f"resolve-{variant}.log")
        if not timing.ok:
            raise RuntimeError(f"{project.name}: resolving {variant} failed, see {log_dir / f'resolve-{variant}.log'}")

    pins = [_pins(variant_dir(project, variant)) for variant in variants]
    if any(p != pins[0] for p in pins):
        raise RuntimeError(f"{project.name}: the variants resolved different dependency versions")

    assert len(commits) == 1
    return commits.pop()
