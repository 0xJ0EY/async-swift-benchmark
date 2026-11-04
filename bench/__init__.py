"""Benchmark harness for the swift-async transformations, see README.md for the methodology."""

import datetime
import sys


def log(message: str) -> None:
    """A progress line with a timestamp on stdout, so long runs can be followed."""
    stamp = datetime.datetime.now().strftime("%H:%M:%S")
    print(f"[{stamp}] {message}", flush=True)


def fail(message: str) -> "NoReturn":  # noqa: F821
    print(f"error: {message}", file=sys.stderr, flush=True)
    sys.exit(1)
