"""A snapshot of the machine and toolchain, so results can be interpreted and reproduced later."""

import datetime
import os
import platform
import re
import subprocess


def _command(command: list[str]) -> str | None:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None

    return result.stdout.strip() if result.returncode == 0 else None


def _sysctl(name: str) -> str | None:
    return _command(["sysctl", "-n", name])


def thermal_state() -> dict:
    """The thermal and CPU speed limits from `pmset -g therm`, empty when nothing has been recorded (all is well)."""
    output = _command(["pmset", "-g", "therm"]) or ""

    # e.g. `CPU_Speed_Limit 	= 100` or `Thermal Warning Level = 0` on some machines
    return {key.strip(): int(value) for key, value in re.findall(r"^\s*([A-Za-z_ ]+?)\s*=\s*(\d+)", output, re.M)}


def power_source() -> str | None:
    output = _command(["pmset", "-g", "batt"]) or ""
    match = re.search(r"drawing from '([^']+)'", output)

    return match[1] if match else None


def low_power_mode() -> bool | None:
    output = _command(["pmset", "-g"]) or ""
    match = re.search(r"^\s*lowpowermode\s+(\d)", output, re.M)

    return match[1] == "1" if match else None


def snapshot() -> dict:
    memory = _sysctl("hw.memsize")

    return {
        "timestamp": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "os": {
            "product_version": _command(["sw_vers", "-productVersion"]),
            "build_version": _command(["sw_vers", "-buildVersion"]),
            "kernel": platform.release(),
        },
        "hardware": {
            "model": _sysctl("hw.model"),
            "cpu": _sysctl("machdep.cpu.brand_string"),
            "logical_cpus": int(_sysctl("hw.ncpu") or 0) or None,
            "performance_cores": int(_sysctl("hw.perflevel0.physicalcpu") or 0) or None,
            "efficiency_cores": int(_sysctl("hw.perflevel1.physicalcpu") or 0) or None,
            "memory_bytes": int(memory) if memory else None,
        },
        "power": {
            "source": power_source(),
            "low_power_mode": low_power_mode(),
            "thermal": thermal_state(),
        },
        "load_average": list(os.getloadavg()),
        "swift_version": _command(["swift", "--version"]),
        "python_version": platform.python_version(),
    }
