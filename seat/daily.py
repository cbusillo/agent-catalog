#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.15"
# ///
import argparse
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime
from datetime import time as clock_time
from pathlib import Path
from typing import Final

CHECKOUT: Final = Path(__file__).resolve().parents[1]
WHAT_RUNS: Final = Path("seat/daily.json")
MAIN: Final = "origin/main"
SECONDS_BEFORE_EACH_FETCH: Final = (0, 15, 60, 240)
FETCH_SECONDS: Final = 120
JOB_SECONDS: Final = 3 * 60 * 60


def say(text: str) -> None:
    sys.stdout.write(f"{datetime.now().astimezone():%Y-%m-%d %H:%M:%S} {text}\n")
    sys.stdout.flush()


def git(*arguments: str) -> None:
    command = ["git", "-C", str(CHECKOUT), *arguments]
    subprocess.run(command, stdin=subprocess.DEVNULL, timeout=FETCH_SECONDS, check=True)  # noqa: S603 git from as-bot's PATH


def fetch_main() -> None:
    for seconds in SECONDS_BEFORE_EACH_FETCH:
        time.sleep(seconds)
        try:
            git("fetch", "--quiet", "origin", "+refs/heads/main:refs/remotes/origin/main")
        except subprocess.SubprocessError as error:
            say(f"main could not be fetched: {error}")
        else:
            return
    say("GitHub did not answer, so what was main at the last fetch runs")


def unpack_main(folder: Path) -> None:
    packed = folder / "main.tar"
    git("archive", "--format=tar", f"--output={packed}", MAIN)
    with tarfile.open(packed) as archive:
        archive.extractall(folder, filter="data")
    packed.unlink()


def ran_well(unpacked: Path, job: list[str]) -> bool:
    script, *arguments = job
    say(f"{' '.join(job)}: started")
    command = ["uv", "run", "--script", "--quiet", str(unpacked / script), *arguments]
    environment = os.environ | {"AGENT_SEAT": str(CHECKOUT)}
    try:
        code = subprocess.run(  # noqa: S603 what main of this catalog lists
            command, env=environment, stdin=subprocess.DEVNULL, timeout=JOB_SECONDS, check=False
        ).returncode
    except subprocess.TimeoutExpired:
        say(f"{' '.join(job)}: stopped, because it did not end within {JOB_SECONDS // 3600} hours")
        return False
    say(f"{' '.join(job)}: ended with {code}")
    return code == 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="daily.py", description="Run what this catalog's main lists for each day.")
    parser.add_argument("--from", dest="start", type=clock_time.fromisoformat, default=clock_time(), help="do nothing before HH:MM")
    if datetime.now().astimezone().time() < (start := parser.parse_args().start):
        say(f"nothing is due before {start:%H:%M}")
        return 0
    fetch_main()
    with tempfile.TemporaryDirectory(prefix="daily.") as made:
        unpack_main(Path(made))
        jobs: list[list[str]] = json.loads((Path(made) / WHAT_RUNS).read_text())
        results = [ran_well(Path(made), job) for job in jobs]
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
