"""The projects under benchmark, as listed in `projects.json`."""

import json
from dataclasses import dataclass
from pathlib import Path

from . import fail

CONFIGS = ("debug", "release")


@dataclass(frozen=True)
class Project:
    name: str
    # A local path (relative to the repository root) or a git URL
    source: str
    commit: str
    configs: tuple[str, ...]


def load_projects(path: Path, only: list[str] | None = None) -> list[Project]:
    try:
        entries = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as error:
        fail(f"unable to read {path}: {error}")

    projects = []
    for entry in entries:
        configs = tuple(entry.get("configs", CONFIGS))
        unknown = set(configs) - set(CONFIGS)
        if unknown:
            fail(f"project {entry['name']}: unknown configs {sorted(unknown)}")

        source = entry["source"]
        # A relative path is one of the repository, e.g. `vapor`, anything with a scheme or `:` is a git URL
        if "://" not in source and ":" not in source and not Path(source).is_absolute():
            source = str((path.parent / source).resolve())

        projects.append(Project(name=entry["name"], source=source, commit=entry["commit"], configs=configs))

    if only:
        missing = set(only) - {p.name for p in projects}
        if missing:
            fail(f"unknown projects {sorted(missing)}, see {path}")
        projects = [p for p in projects if p.name in only]

    return projects
