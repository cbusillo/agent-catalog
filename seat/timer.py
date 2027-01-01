#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.15"
# ///
import argparse
import os
import plistlib
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import time as clock_time
from pathlib import Path
from typing import Any, Final

CHECKOUT: Final = Path(__file__).resolve().parents[1]
OTHER_DISKS: Final = Path("/Volumes")
LABEL: Final = "agent-catalog.daily"
MORNING: Final = "06:00"
SEAT_ROOT: Final = "AGENT_SEAT_ROOT"
LAUNCHCTL_SECONDS: Final = 30
SECONDS_TO_STOP: Final = 20
LINES_SHOWN: Final = 12
WHAT_LAUNCHD_SAYS: Final = re.compile(r"^\t(?:state|runs|last exit code) = .+$", re.MULTILINE)


class TimerError(Exception):
    pass


def say(text: str) -> None:
    sys.stdout.write(f"{text}\n")


def output_of(command: list[str]) -> str | None:
    done = subprocess.run(command, capture_output=True, text=True, timeout=LAUNCHCTL_SECONDS, check=False)  # noqa: S603 git or launchctl
    return done.stdout if done.returncode == 0 else None


@dataclass(frozen=True)
class Timer:
    label: str
    at: clock_time

    @property
    def file(self) -> Path:
        return Path.home() / "Library" / "LaunchAgents" / f"{self.label}.plist"

    @property
    def log(self) -> Path:
        return Path.home() / "Library" / "Logs" / "agent-catalog" / f"{self.label}.log"

    @property
    def domain(self) -> str:
        return f"gui/{os.getuid()}"

    @property
    def wanted(self) -> dict[str, Any]:
        seat = CHECKOUT / "seat"
        root = os.environ.get(SEAT_ROOT)
        return {
            "Label": self.label,
            "ProgramArguments": [str(seat / "as-bot"), str(seat / "daily.py"), "--from", f"{self.at:%H:%M}"],
            "StartCalendarInterval": {"Hour": self.at.hour, "Minute": self.at.minute},
            "RunAtLoad": True,
            "StandardOutPath": str(self.log),
            "StandardErrorPath": str(self.log),
            **({"EnvironmentVariables": {SEAT_ROOT: root}} if root else {}),
        }

    def written(self) -> dict[str, Any] | None:
        try:
            return plistlib.loads(self.file.read_bytes())
        except FileNotFoundError, plistlib.InvalidFileException:
            return None

    def as_launchd_has_it(self) -> str | None:
        return output_of(["launchctl", "print", f"{self.domain}/{self.label}"])

    def stop(self) -> None:
        if self.as_launchd_has_it() is None:
            return
        output_of(["launchctl", "bootout", f"{self.domain}/{self.label}"])
        give_up = time.monotonic() + SECONDS_TO_STOP
        while self.as_launchd_has_it() is not None:
            if time.monotonic() > give_up:
                message = f"launchd did not stop {self.label} within {SECONDS_TO_STOP} seconds. Run the same command again"
                raise TimerError(message)
            time.sleep(0.2)

    def start(self) -> None:
        if output_of(["launchctl", "bootstrap", self.domain, str(self.file)]) is None:
            message = f"launchd did not take {self.file}. Run install again, and if it still fails: launchctl print {self.domain}"
            raise TimerError(message)


def refuse_a_checkout_launchd_cannot_use() -> None:
    if CHECKOUT.is_relative_to(OTHER_DISKS):
        message = (
            f"{CHECKOUT} is on another disk, and macOS lets no launchd job read there. Install from the checkout in the home folder"
        )
        raise TimerError(message)
    if (output_of(["git", "-C", str(CHECKOUT), "branch", "--show-current"]) or "").strip() != "main":
        message = f"{CHECKOUT} is not on main. Install from the checkout that is, because the timer starts files in it every day"
        raise TimerError(message)


def install(timer: Timer) -> None:
    refuse_a_checkout_launchd_cannot_use()
    if timer.written() == timer.wanted and timer.as_launchd_has_it() is not None:
        say(f"{timer.label} is already installed, and nothing changed.")
        return
    timer.stop()
    for file in (timer.file, timer.log):
        file.parent.mkdir(parents=True, exist_ok=True)
    timer.file.write_bytes(plistlib.dumps(timer.wanted))
    timer.start()
    say(f"{timer.label} is installed: every day at {timer.at:%-I:%M %p}, and at a login after that. Now: {timer.log}")


def show(timer: Timer) -> None:
    written, launchd = timer.written(), timer.as_launchd_has_it()
    if written is None and launchd is None:
        say(f"{timer.label} is not installed.")
        return
    if written is None or launchd is None:
        missing = "its file is gone" if written is None else "launchd does not have it"
        say(f"{timer.label} is only half installed: {missing}. Run install.")
    if written is not None:
        at = written["StartCalendarInterval"]
        say(f"{timer.label} starts every day at {at['Hour']:02}:{at['Minute']:02}: {' '.join(written['ProgramArguments'])}")
    for line in WHAT_LAUNCHD_SAYS.findall(launchd or ""):
        say(f"  {line.strip()}")
    said = timer.log.read_text(errors="replace").splitlines() if timer.log.exists() else []
    say(
        "\n".join([f"The end of {timer.log}:", *(f"  {line}" for line in said[-LINES_SHOWN:])])
        if said
        else "It has written no log yet."
    )


def remove(timer: Timer) -> None:
    timer.stop()
    timer.file.unlink(missing_ok=True)
    say(f"{timer.label} is not installed any more. Its log stays: {timer.log}")


def main() -> int:
    commands = {"install": install, "show": show, "remove": remove}
    parser = argparse.ArgumentParser(prog="timer.py", description="The one timer that starts this catalog's daily jobs on this Mac.")
    parser.add_argument("command", choices=commands)
    parser.add_argument("--label", default=LABEL, help="another name, to try one beside the real one")
    parser.add_argument("--at", type=clock_time.fromisoformat, default=MORNING, metavar="HH:MM", help=f"by default {MORNING}")
    options = parser.parse_args()
    try:
        commands[options.command](Timer(options.label, options.at))
    except TimerError as error:
        say(f"{options.command} stopped: {error}.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
