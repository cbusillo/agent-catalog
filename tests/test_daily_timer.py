import os
import plistlib
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

import pytest

CATALOG: Final = Path(__file__).resolve().parents[1]
JOB: Final = "import os, pathlib, sys\nprint('did', *sys.argv[1:], os.environ['AGENT_SEAT'])\nsys.exit(int(sys.argv[2]))\n"
UV: Final = f'#!/bin/sh\nexec \'{sys.executable}\' "$4" "$5" "$6"\n'
LAUNCHCTL: Final = """#!/bin/sh
echo "$1" >> "$HOME/launchctl-calls"
case "$1" in
  print) [ -f "$HOME/loaded" ] && printf '\\tstate = not running\\n\\truns = 1\\n\\tlast exit code = 125\\n' ;;
  bootstrap) [ ! -f "$HOME/loaded" ] && touch "$HOME/loaded" ;;
  bootout) rm "$HOME/loaded" ;;
esac
"""


class Mac:
    def __init__(self, folder: Path) -> None:
        self.home = folder
        self.tools = folder / "tools"
        self.tools.mkdir()
        for name, text in (("uv", UV), ("launchctl", LAUNCHCTL)):
            (self.tools / name).write_text(text)
            (self.tools / name).chmod(0o755)
        self.github = folder / "github.git"
        self.checkout = folder / "checkout"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.github)], check=True)  # noqa: S603, S607 a folder the test made
        subprocess.run(["git", "clone", "-q", str(self.github), str(self.checkout)], check=True, capture_output=True)  # noqa: S603, S607 a folder the test made
        self.git("checkout", "-q", "-B", "main")
        (self.checkout / "seat").mkdir()
        for name in ("daily.py", "timer.py"):
            shutil.copy(CATALOG / "seat" / name, self.checkout / "seat" / name)
        (self.checkout / "job.py").write_text(JOB)
        self.lists('[["job.py", "first", "0"]]')
        self.lands()

    def git(self, *arguments: str) -> None:
        identity = ["-c", "user.name=A Tester", "-c", "user.email=tester@example.com"]
        command = ["git", "-C", str(self.checkout), *identity, *arguments]
        subprocess.run(command, check=True, capture_output=True)  # noqa: S603 git on a folder the test made

    def lists(self, jobs: str) -> None:
        (self.checkout / "seat" / "daily.json").write_text(jobs)

    def lands(self) -> None:
        self.git("add", ".")
        self.git("commit", "-q", "-m", "Change what runs")
        self.git("push", "-q", "origin", "main")

    def runs(self, script: str, *arguments: str) -> subprocess.CompletedProcess[str]:
        env = {"HOME": str(self.home), "PATH": f"{self.tools}:{os.environ['PATH']}"}
        command = [sys.executable, str(self.checkout / "seat" / script), *arguments]
        return subprocess.run(command, env=env, capture_output=True, text=True, check=False)  # noqa: S603 the catalog's own script

    @property
    def timer_file(self) -> Path:
        return self.home / "Library" / "LaunchAgents" / "agent-catalog.daily.plist"

    def launchctl_calls(self) -> list[str]:
        return (self.home / "launchctl-calls").read_text().split()


@pytest.fixture
def mac(tmp_path: Path) -> Mac:
    return Mac(tmp_path)


def test_what_is_on_main_runs_even_when_the_checkout_is_behind_changed_and_in_the_middle_of_a_merge(mac: Mac) -> None:
    mac.lists('[["job.py", "newest", "0"]]')
    mac.lands()
    mac.git("reset", "-q", "--hard", "HEAD~1")
    mac.lists("<<<<<<< HEAD")
    (mac.checkout / "job.py").write_text("<<<<<<< HEAD")
    (mac.checkout / ".git" / "MERGE_HEAD").write_text("0" * 40)

    done = mac.runs("daily.py")

    assert (done.returncode, f"did newest 0 {mac.checkout}" in done.stdout) == (0, True)
    assert (mac.checkout / "job.py").read_text() == "<<<<<<< HEAD"


def test_a_job_that_fails_is_reported_and_keeps_no_later_one_from_running(mac: Mac) -> None:
    mac.lists('[["job.py", "first", "3"], ["job.py", "second", "0"]]')
    mac.lands()

    done = mac.runs("daily.py")

    assert done.returncode == 1
    assert "job.py first 3: ended with 3" in done.stdout
    assert "did second" in done.stdout


def test_a_mac_that_starts_before_the_morning_runs_nothing_yet(mac: Mac) -> None:
    last_minute_of_the_day = "23:59"
    if datetime.now().astimezone() + timedelta(minutes=2) > datetime.now().astimezone().replace(hour=23, minute=59):
        pytest.skip("the day is almost over")

    assert "did" not in mac.runs("daily.py", "--from", last_minute_of_the_day).stdout


def test_a_second_install_changes_nothing_and_one_with_another_time_replaces_the_first(mac: Mac) -> None:
    assert mac.runs("timer.py", "install").returncode == 0
    first = mac.timer_file.read_bytes()
    assert "nothing changed" in mac.runs("timer.py", "install").stdout
    assert mac.timer_file.read_bytes() == first
    assert mac.launchctl_calls().count("bootstrap") == 1

    assert mac.runs("timer.py", "install", "--at", "07:15").returncode == 0
    assert plistlib.loads(mac.timer_file.read_bytes())["StartCalendarInterval"] == {"Hour": 7, "Minute": 15}
    assert mac.launchctl_calls().count("bootout") == 1


def test_the_timer_names_no_python_and_no_versioned_path_an_update_could_remove(mac: Mac) -> None:
    mac.runs("timer.py", "install")

    written = plistlib.loads(mac.timer_file.read_bytes())
    seat = mac.checkout / "seat"
    assert written["ProgramArguments"] == [str(seat / "as-bot"), str(seat / "daily.py"), "--from", "09:00"]
    assert written["RunAtLoad"] is True


def test_show_tells_not_installed_half_installed_and_a_failed_run_apart(mac: Mac) -> None:
    assert "is not installed" in mac.runs("timer.py", "show").stdout
    mac.runs("timer.py", "install")
    assert "last exit code = 125" in mac.runs("timer.py", "show").stdout
    (mac.home / "loaded").unlink()
    assert "launchd does not have it" in mac.runs("timer.py", "show").stdout


def test_remove_leaves_no_timer_and_is_safe_to_run_twice(mac: Mac) -> None:
    mac.runs("timer.py", "install")

    assert [mac.runs("timer.py", "remove").returncode for _ in range(2)] == [0, 0]
    assert not mac.timer_file.exists()
    assert not (mac.home / "loaded").exists()


def test_a_checkout_that_is_not_on_main_gets_no_timer(mac: Mac) -> None:
    mac.git("checkout", "-q", "-b", "work/something")

    assert mac.runs("timer.py", "install").returncode == 1
    assert not mac.timer_file.exists()
