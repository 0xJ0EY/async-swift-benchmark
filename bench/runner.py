"""Running a command while measuring its wall-clock time and the CPU time of all its (waited-for) descendants."""

import os
import resource
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Timing:
    wall_s: float
    user_s: float
    sys_s: float
    exit_code: int
    timed_out: bool

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def as_dict(self) -> dict:
        return {
            "wall_s": self.wall_s,
            "user_s": self.user_s,
            "sys_s": self.sys_s,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
        }


def timed(
    command: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    log: Path | None = None,
    timeout: float | None = None,
) -> Timing:
    """Runs the command with its output (stdout and stderr) in `log`, or discarded.

    The command gets its own process group, so a timeout kills the whole tree, e.g. `swift test` and its `xctest`.
    """
    sink = open(log, "wb") if log else subprocess.DEVNULL

    try:
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        start = time.perf_counter_ns()

        process = subprocess.Popen(
            command, cwd=cwd, env=env, stdout=sink, stderr=subprocess.STDOUT, start_new_session=True
        )

        timed_out = False
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        except BaseException:
            # e.g. ^C, which doesn't reach the command in its own session, so it would keep running in the background
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise

        end = time.perf_counter_ns()
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
    finally:
        if log:
            sink.close()

    return Timing(
        wall_s=(end - start) / 1e9,
        user_s=after.ru_utime - before.ru_utime,
        sys_s=after.ru_stime - before.ru_stime,
        exit_code=process.returncode,
        timed_out=timed_out,
    )


def output(command: list[str], *, cwd: Path | None = None, check: bool = True) -> str:
    """The stdout of a short, untimed command, e.g. `git rev-parse HEAD`."""
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True)

    if check and result.returncode != 0:
        raise RuntimeError(f"`{' '.join(command)}` failed ({result.returncode}): {result.stderr.strip()}")

    return result.stdout.strip()
