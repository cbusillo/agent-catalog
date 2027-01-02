import json
import os
import subprocess
import sys
import uuid
from collections.abc import Generator
from pathlib import Path

import pytest
from test_launch_script import CONTEXT_PANEL, FAILED, GH, OWN, REFUSED, end_every_server, needs_tmux
from test_tell_script import BUILDER, LOOK, UV, Desk

pytestmark = needs_tmux
BOTH = pytest.mark.parametrize("harness", ["claude", "codex"])
SSH = """#!/bin/sh
env > "FOLDER/ssh-environment"
while :; do case $1 in -o) shift 2 ;; -*) shift ;; *) break ;; esac; done
shift
refuse() { echo "Connection refused" >&2; exit 255; }
[ ! -e "FOLDER/cut" ] || refuse
if [ -e "FOLDER/cut-at" ]; then case "$*" in *"$(cat "FOLDER/cut-at")"*) refuse ;; esac; fi
cd "FOLDER/machine" || refuse
env -i HOME="$PWD" PATH="MACHINE_PATH" BUILDER_DESK="FOLDER" sh -c "$*"
done=$?
if [ -e "FOLDER/drop-after" ]; then case "$*" in *"$(cat "FOLDER/drop-after")"*) refuse ;; esac; fi
exit $done
"""
SYSTEMD_RUN = """#!/bin/sh
echo "$*" >> "$BUILDER_DESK/limited"
while :; do case $1 in -p) shift 2 ;; -*) shift ;; *) break ;; esac; done
exec "$@"
"""
THE_LOGIN_THERE = f"a-login-{uuid.uuid4()}"
SECRET = f"a-seats-secret-{uuid.uuid4()}"


def git(folder: Path, *words: str) -> str:
    identity = ("-c", "user.name=A Seat", "-c", "user.email=seat@example.invalid")
    return subprocess.run(["git", *identity, "-C", str(folder), *words], capture_output=True, text=True, check=True).stdout  # noqa: S603, S607 git on a folder the test made


class Afar(Desk):
    @property
    def project(self) -> Path:
        return self.folder / "project"

    @property
    def machine(self) -> Path:
        return self.folder / "machine"

    def there(self, name: str = "demo") -> Path:
        return self.machine / "builders" / self.files(name).name

    def env(self, **extra: str) -> dict[str, str]:
        return super().env(AGENT_MACHINES=str(self.folder / "private" / "machines.json"), **extra)

    def has_a_machine(self) -> None:
        programs = self.machine / ".local" / "bin"
        programs.mkdir(parents=True)
        for name, script in (("claude", BUILDER), ("codex", BUILDER), ("uv", UV), ("systemd-run", SYSTEMD_RUN)):
            (programs / name).write_text(script)
            (programs / name).chmod(0o755)
        (self.machine / ".profile").write_text(f'export PATH="{programs}:{os.environ["PATH"]}"\n')
        for login in ("accounts/claude/.credentials.json", "accounts/codex/auth.json"):
            (self.machine / login).parent.mkdir(parents=True)
            (self.machine / login).write_text(THE_LOGIN_THERE)
        self.signed_in(("claude-work", "claude"), ("codex-main", "codex"))
        self.stand_in("ssh", SSH.replace("FOLDER", str(self.folder)).replace("MACHINE_PATH", os.environ["PATH"]))

    def signed_in(self, *profiles: tuple[str, str]) -> None:
        same = {str(self.profiles / here): str(self.machine / "accounts" / there) for here, there in profiles}
        machine = {"ssh": "one", "most": 2, "limits": ["CPUQuota=1200%", "MemoryMax=40G"], "profiles": same}
        (self.folder / "private" / "machines.json").write_text(json.dumps({"linux": machine}))

    def has_a_project(self) -> None:
        self.project.mkdir()
        git(self.project, "init", "-q", "-b", "work/task")
        git(self.project, "config", "core.autocrlf", "false")
        git(self.project, "remote", "add", "origin", "git@github.com:example/project.git")
        (self.project / "picture").write_bytes(bytes(range(256)))
        (self.project / "windows.txt").write_bytes(b"one\r\ntwo \xe9\r\n")
        for name, text in (
            (".gitignore", ".env\nlocal/\n.venv/\n"),
            ("kept.py", "kept\n"),
            ("changed.py", "old\n"),
            ("gone.py", "x\n"),
        ):
            (self.project / name).write_text(text)
        git(self.project, "add", ".")
        git(self.project, "commit", "-qm", "base")
        git(self.project, "update-ref", "refs/remotes/origin/main", "HEAD")
        (self.project / ".env").write_text(f"KEY={SECRET}\n")
        (self.project / "uncommitted.py").write_text("from the seat\n")

    def start_there(self, harness: str = "claude", name: str = "demo", **extra: str) -> subprocess.CompletedProcess[str]:
        why = ("--harness", harness, "--because", "a test")
        where = ("--cwd", str(self.project), "--on", "linux")
        return self.launch("start", name, "--brief", "brief.md", *where, *why, **extra)

    def started(self, harness: str = "claude") -> None:
        done = self.start_there(harness)
        assert done.returncode == 0, done.stdout + done.stderr
        self.runs_of_the_builder(1)

    def builder_changes_its_files(self) -> None:
        work = self.there() / "work"
        (work / "changed.py").write_text("new\n")
        (work / "gone.py").unlink()
        (work / "added.py").write_text("added\n")
        (work / "picture").write_bytes(bytes(range(255, -1, -1)))
        (work / "windows.txt").write_bytes(b"one\r\nthree \xe9\r\n")
        (self.there() / "evidence" / "proof.txt").write_text("seen")

    def ended_there(self) -> None:
        (self.folder / "may-end").touch()
        assert "demo needs you: it ended" in self.launch("wait", "demo").stdout

    def cut(self) -> None:
        (self.folder / "cut").touch()

    def connect(self) -> None:
        (self.folder / "cut").unlink()

    def back(self) -> Path:
        return self.files() / "there"


@pytest.fixture
def afar(tmp_path: Path) -> Generator[Afar]:
    made = Afar(tmp_path)
    made.tools.mkdir()
    for program, script in (("context-panel", CONTEXT_PANEL), ("uv", UV), ("gh", GH)):
        made.stand_in(program, script)
    (tmp_path / "merged" / "example/project").mkdir(parents=True)
    (tmp_path / "merged" / "example/project" / "HEAD:DIRECTION.md").write_text(OWN)
    made.has_a_bot()
    made.has_a_claude_and_a_codex_account()
    made.has_a_machine()
    made.has_a_project()
    (tmp_path / "brief.md").write_text("Work through the steps.\n")
    yield made
    (tmp_path / "may-end").touch()
    for folder in (tmp_path / "machine" / "builders").glob("*"):
        there = Afar(tmp_path)
        there.root = folder / "sessions"
        end_every_server(there)


@BOTH
def test_a_builder_on_a_machine_gets_the_work_its_brief_its_directions_and_its_limits_and_the_start_says_what_it_lacks(
    afar: Afar, harness: str
) -> None:
    started = afar.start_there(harness)
    run = afar.runs_of_the_builder(1)[0]
    work = afar.there() / "work"

    assert started.returncode == 0, started.stdout
    assert "It runs on linux, on the" in started.stdout
    assert "Its worker has the DIRECTION.md of example/project." in started.stdout
    assert "Its worker is MISSING a GitHub login" in started.stdout
    assert run["prompt"] == "Work through the steps.\n"
    assert Path(run["cwd"]).resolve() == work.resolve()
    assert (work / "uncommitted.py").read_text() == "from the seat\n"
    assert git(work, "status", "--porcelain", "--branch").splitlines() == ["## work/task", "?? uncommitted.py"]
    assert git(work, "log", "--format=%s", "origin/main") == "base\n"
    assert "-p CPUQuota=1200% -p MemoryMax=40G /usr/bin/env" in (afar.folder / "limited").read_text()
    assert afar.receipts()[0]["provider"] == {"claude": "anthropic", "codex": "openai"}[harness]


def test_no_ignored_file_and_nothing_of_the_seats_bot_or_its_logins_reaches_the_machine(afar: Afar) -> None:
    bot = json.loads(afar.bot_settings.read_text())
    bot["env"]["A_BOT_TOKEN"] = SECRET
    afar.bot_settings.write_text(json.dumps(bot))
    (afar.profiles / "claude-work" / ".credentials.json").write_text(SECRET)
    assert afar.start_there(A_SEATS_KEY=SECRET).returncode == 0

    sent = subprocess.run(["grep", "-rl", SECRET, str(afar.machine)], capture_output=True, text=True, check=False)  # noqa: S603, S607 a search in the test's own folder
    assert sent.stdout == ""


@BOTH
def test_close_brings_every_change_the_transcript_the_evidence_and_the_output_back_and_then_frees_the_machine(
    afar: Afar, harness: str
) -> None:
    (afar.folder / "answer").write_text("The last words.")
    afar.started(harness)
    afar.builder_changes_its_files()
    for name in ("local", ".venv"):
        (afar.there() / "work" / name).mkdir()
        (afar.there() / "work" / name / "notes.txt").write_text("ignored")
    there = afar.there()
    afar.ended_there()

    closed = afar.launch("close", "demo")
    again = afar.launch("close", "demo")

    changes = {" M changed.py", " D gone.py", " M picture", " M windows.txt", "?? added.py", "?? uncommitted.py"}
    assert closed.returncode == 0, closed.stdout
    assert set(git(afar.project, "status", "--porcelain").splitlines()) == changes
    assert (afar.project / "picture").read_bytes() == bytes(range(255, -1, -1))
    assert (afar.project / "windows.txt").read_bytes() == b"one\r\nthree \xe9\r\n"
    assert (afar.project / ".env").read_text() == f"KEY={SECRET}\n"
    assert "Work through the steps." in "".join(path.read_text() for path in afar.files().rglob("*.jsonl"))
    assert (afar.back() / "evidence" / "proof.txt").read_text() == "seen"
    assert (afar.back() / "work" / "local" / "notes.txt").read_text() == "ignored"
    assert not (afar.back() / "work" / ".venv").exists()
    assert "The last words." in (afar.root / "demo.log").read_text()
    assert not there.exists()
    assert git(afar.project, "for-each-ref", "refs/builders") == ""
    assert (again.returncode, again.stdout) == (0, closed.stdout)


@BOTH
def test_only_the_builders_own_transcript_and_never_the_login_there_comes_back(afar: Afar, harness: str) -> None:
    other = afar.machine / "accounts" / "claude" / "projects" / "-another-builder" / "someone-elses.jsonl"
    other.parent.mkdir(parents=True)
    other.touch()
    afar.started(harness)
    afar.launch("status", "demo")

    found = [path for path in afar.files().rglob("*") if path.is_file() and not path.is_symlink()]
    assert other.name not in {path.name for path in found}
    assert not [path for path in found if THE_LOGIN_THERE.encode() in path.read_bytes()]


def test_an_edit_within_a_second_of_the_last_copy_that_keeps_the_size_still_comes_back(afar: Afar) -> None:
    afar.started()
    file = afar.there() / "work" / "changed.py"
    for text, nanoseconds in (("one\n", 0), ("two\n", 1_000_000)):
        file.write_text(text)
        os.utime(file, ns=(nanoseconds, nanoseconds))
        (afar.files() / "brought").unlink(missing_ok=True)
        afar.launch("status", "demo")

    assert (afar.back() / "work" / "changed.py").read_text() == "two\n"


def test_close_closes_nothing_while_the_machine_does_not_answer_and_all_of_it_once_it_does(afar: Afar) -> None:
    afar.started()
    afar.ended_there()
    (afar.there() / "work" / "late.py").write_text("late\n")
    afar.cut()

    failed = afar.launch("close", "demo")
    still_open = "closed_at" not in afar.record()
    afar.connect()
    closed = afar.launch("close", "demo")

    assert (failed.returncode, still_open) == (FAILED, True)
    assert "linux could not be reached" in failed.stdout
    assert closed.returncode == 0, closed.stdout
    assert (afar.project / "late.py").read_text() == "late\n"


def test_close_removes_nothing_there_when_the_bringing_back_breaks_and_works_when_run_again(afar: Afar) -> None:
    afar.started()
    afar.ended_there()
    (afar.there() / "work" / "late.py").write_text("late\n")
    (afar.folder / "cut-at").write_text("rsync --server")

    failed = afar.launch("close", "demo")
    kept = (afar.there() / "work" / "late.py").exists()
    (afar.folder / "cut-at").unlink()
    closed = afar.launch("close", "demo")

    assert (failed.returncode, kept) == (FAILED, True)
    assert "its work is not all back" in failed.stdout
    assert closed.returncode == 0, closed.stdout
    assert (afar.project / "late.py").read_text() == "late\n"


def test_a_running_builder_is_not_closed_and_its_files_so_far_are_safe_here_when_the_machine_loses_it(afar: Afar) -> None:
    afar.started()
    afar.builder_changes_its_files()
    running = afar.launch("status", "demo")
    refused = afar.launch("close", "demo")
    there = afar.there()
    there.rename(there.with_name("lost"))

    gone = afar.launch("status", "demo")
    not_closed = afar.launch("close", "demo")
    there.with_name("lost").rename(there)

    assert running.stdout.startswith("demo: running")
    assert refused.returncode == REFUSED
    assert not (afar.project / "added.py").exists()
    assert (afar.back() / "work" / "added.py").read_text() == "added\n"
    assert gone.stdout.startswith("UNKNOWN: ")
    assert f"is in {afar.files()}" in gone.stdout
    assert (not_closed.returncode, "closed_at" in afar.record()) == (FAILED, False)


def test_work_changed_on_both_sides_is_overwritten_on_neither_until_the_seat_says_it_took_what_it_wants(afar: Afar) -> None:
    afar.started()
    afar.builder_changes_its_files()
    (afar.project / "changed.py").write_text("the seat's own\n")
    afar.ended_there()

    failed = afar.launch("close", "demo")
    told = afar.tell("Go on.")
    unchanged = (afar.project / "changed.py").read_text()
    safe = (afar.back() / "work" / "changed.py").read_text()
    way_out = failed.stdout.partition("run git ")[2].partition(",")[0].split()
    git(afar.project, *way_out)
    closed = afar.launch("close", "demo")

    assert (failed.returncode, told.returncode) == (FAILED, FAILED)
    assert (unchanged, safe) == ("the seat's own\n", "new\n")
    assert closed.returncode == 0, closed.stdout
    assert (afar.project / "changed.py").read_text() == "the seat's own\n"


def test_a_file_git_ignores_here_is_not_overwritten_by_one_the_builder_added_at_its_place(afar: Afar) -> None:
    afar.started()
    (afar.there() / "work" / ".gitignore").write_text("local/\n")
    (afar.there() / "work" / ".env").write_text("KEY=a-test-value\n")
    afar.ended_there()

    failed = afar.launch("close", "demo")

    assert failed.returncode == FAILED
    assert ".env: already exists" in failed.stdout
    assert (afar.project / ".env").read_text() == f"KEY={SECRET}\n"
    assert ".env" in (afar.project / ".gitignore").read_text()


def test_what_the_builder_committed_comes_back_as_plain_changes(afar: Afar) -> None:
    afar.started()
    work = afar.there() / "work"
    (work / "added.py").write_text("added\n")
    git(work, "add", "added.py")
    git(work, "commit", "-qm", "its own commit")
    afar.ended_there()

    assert afar.launch("close", "demo").returncode == 0
    assert git(afar.project, "status", "--porcelain") == "?? added.py\n?? uncommitted.py\n"
    assert git(afar.project, "log", "--format=%s") == "base\n"
    assert git(afar.back() / "work", "log", "-1", "--format=%s") == "its own commit\n"


@BOTH
def test_a_message_reaches_a_builder_on_a_machine_running_or_ended_and_an_ended_one_gets_what_the_seat_changed(
    afar: Afar, harness: str
) -> None:
    afar.started(harness)
    (afar.there() / "work" / "local").mkdir()
    (afar.there() / "work" / "local" / "notes.txt").touch()
    running = afar.tell("Use GREEN.")
    (afar.there() / "work" / "added.py").write_text("added\n")
    afar.ended_there()
    (afar.project / "changed.py").write_text("after review\n")
    git(afar.project, "add", "added.py")
    git(afar.project, "commit", "-qam", "landed by the seat")

    ended = afar.tell("Add a heading.")
    again = afar.tell("Add a heading.")

    work = afar.there() / "work"
    assert (running.returncode, ended.returncode, again.returncode) == (0, 0, 0), running.stdout + ended.stdout + again.stdout
    assert "it had ended, and continues with it" in ended.stdout
    assert "was already told this text" in again.stdout
    assert len((afar.folder / "limited").read_text().splitlines()) == len(afar.runs_of_the_builder(2))
    assert afar.runs_of_the_builder(2)[1]["prompt"].endswith("Add a heading.\n")
    assert (work / "changed.py").read_text() == "after review\n"
    assert (work / "local" / "notes.txt").is_file()
    assert git(work, "log", "-1", "--format=%s") == "landed by the seat\n"
    assert git(work, "status", "--porcelain") == "?? uncommitted.py\n"


def test_an_account_the_machine_is_not_signed_in_to_starts_nothing(afar: Afar) -> None:
    afar.signed_in(("codex-main", "codex"))

    refused = afar.start_there()

    assert refused.returncode == REFUSED
    assert "linux is not signed in to the anthropic account 'work' Use next chose" in refused.stdout
    assert not (afar.machine / "builders").exists()
    assert afar.receipts() == []


def test_a_machine_takes_only_so_many_builders_and_a_start_past_that_leaves_nothing(afar: Afar) -> None:
    afar.started()
    second = afar.start_there(name="second")
    third = afar.start_there(name="third")

    assert second.returncode == 0, second.stdout
    assert third.returncode == REFUSED
    assert afar.there("second").name in third.stdout
    assert {path.name for path in afar.there().parent.iterdir()} == {afar.there().name, afar.there("second").name}
    assert not [path for path in afar.root.iterdir() if path.name.startswith("third")]


def test_a_start_the_launcher_there_refuses_leaves_nothing_on_either_side(afar: Afar) -> None:
    (afar.machine / ".local" / "bin" / "uv").write_text("#!/bin/sh\necho 'refused: a reason'\nexit 1\n")

    refused = afar.start_there()

    assert refused.returncode == REFUSED
    assert "a reason" in refused.stdout
    assert list((afar.machine / "builders").iterdir()) == []
    assert not [path for path in afar.root.iterdir() if path.name.startswith("demo")]


def test_a_start_cut_off_while_it_sends_starts_nothing_and_the_same_start_works_afterwards(afar: Afar) -> None:
    (afar.folder / "cut-at").write_text("rsync --server")
    failed = afar.start_there()
    left = (list((afar.machine / "builders").iterdir()), (afar.root / "demo.json").exists())
    (afar.folder / "cut-at").unlink()

    assert failed.returncode == FAILED
    assert "nothing was started on linux" in failed.stdout
    assert left == ([], False)
    assert afar.start_there().returncode == 0


def test_a_start_whose_answer_is_lost_keeps_its_record_so_the_builder_is_found_and_never_started_twice(afar: Afar) -> None:
    (afar.folder / "drop-after").write_text("directions.json")
    unknown = afar.start_there()
    (afar.folder / "drop-after").unlink()
    again = afar.start_there()

    assert unknown.returncode == FAILED
    assert "check it with launch.py status demo" in unknown.stdout
    assert again.returncode == REFUSED
    assert afar.launch("status", "demo").stdout.startswith("demo: running")
    assert len(afar.runs_of_the_builder(1)) == 1


def test_a_wait_says_so_when_the_machine_is_away(afar: Afar) -> None:
    afar.started()
    afar.cut()

    said = afar.launch("wait", "demo").stdout

    assert "demo needs you: it cannot be read" in said
    assert "linux could not be reached" in said


def test_look_says_where_a_builder_runs_and_that_one_on_a_machine_that_is_away_is_unknown(afar: Afar) -> None:
    afar.started()

    def looked() -> str:
        command = [sys.executable, str(LOOK)]
        said = subprocess.run(command, cwd=afar.folder, env=afar.env(), capture_output=True, text=True, check=True).stdout  # noqa: S603 the catalog's own script
        return next(line for line in said.splitlines() if " demo " in line)

    here = looked()
    afar.cut()

    assert here.split()[0] == "working"
    assert ", on linux" in here
    assert looked().split()[0] == "unknown"
