import runpy
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

NOW: Final = 1_800_000_000
NEVER_ANSWERS: Final = 75
PASSED: Final = "scripted-seconds-passed"
# Only ends a run that would never end; no answer waits for it.
HUNG_SECONDS: Final = 600


def on_a_scripted_clock(folder: Path, script: Path, *arguments: str) -> list[str]:
    return [sys.executable, __file__, str(folder / PASSED), str(script), *arguments]


def seconds_passed(folder: Path) -> float:
    return float((folder / PASSED).read_text())


class ScriptedClock:
    # It moves only when the script sleeps or waits out a command that never answers, never because the machine is slow.
    def __init__(self) -> None:
        self.passed = 0.0

    def monotonic(self) -> float:
        return self.passed

    def time(self) -> float:
        return NOW + self.passed

    def sleep(self, seconds: float) -> None:
        self.passed += seconds


def run_script(clock: ScriptedClock, script: str, arguments: list[str]) -> None:
    really_run: Callable[..., subprocess.CompletedProcess[Any]] = subprocess.run

    def run(command: list[str], *, timeout: float | None = None, **options: object) -> subprocess.CompletedProcess[Any]:
        done = really_run(command, **options)
        if done.returncode != NEVER_ANSWERS:
            return done
        if timeout is None:
            sys.exit(f"{command[0]} never answers, and the script put no limit on waiting for it")
        clock.sleep(timeout)
        raise subprocess.TimeoutExpired(command, timeout)

    stand_ins = {(time, "monotonic"): clock.monotonic, (time, "time"): clock.time, (time, "sleep"): clock.sleep}
    for (module, name), stand_in in {**stand_ins, (subprocess, "run"): run}.items():
        setattr(module, name, stand_in)
    sys.argv = [script, *arguments]
    sys.path[0] = str(Path(script).parent)
    runpy.run_path(script, run_name="__main__")


def main() -> None:
    passed, script, *arguments = sys.argv[1:]
    clock = ScriptedClock()
    try:
        run_script(clock, script, arguments)
    finally:
        Path(passed).write_text(str(clock.passed))


if __name__ == "__main__":
    main()
