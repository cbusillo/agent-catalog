import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Generator
from pathlib import Path

import pytest
from test_launch_script import CLAUDE_ACCOUNT, CODEX_ACCOUNT, CONTEXT_PANEL, FAILED, GH, OWN, REFUSED, end_every_server, needs_tmux
from test_tell_script import BUILDER, LOOK, SCRIPTS, UV, WITHIN_SECONDS, Desk

pytestmark = needs_tmux
BOTH = pytest.mark.parametrize("harness", ["claude", "codex"])
SSH = """#!/bin/sh
env > "FOLDER/ssh-environment"
while :; do case $1 in -o) shift 2 ;; -*) shift ;; *) break ;; esac; done
user=$1; shift
refuse() { echo "Connection refused" >&2; exit 255; }
[ ! -e "FOLDER/cut" ] || refuse
if [ -e "FOLDER/cut-at" ]; then case "$*" in *"$(cat "FOLDER/cut-at")"*) refuse ;; esac; fi
cd "FOLDER/machine/$user" || refuse
env -i HOME="$PWD" PATH="MACHINE_PATH" BUILDER_DESK="FOLDER" sh -c "$*"
done=$?
if [ -e "FOLDER/drop-after" ]; then case "$*" in *"$(cat "FOLDER/drop-after")"*) refuse ;; esac; fi
exit $done
"""
SECRET = f"a-seats-secret-{uuid.uuid4()}"
WITH_SHORT_WAITS = """
import sys
sys.path.insert(0, sys.argv.pop(1))
import launch
launch.LOOK_AGAIN_THERE_SECONDS = 0.1
launch.AWAY_SECONDS = float(sys.argv.pop(1))
sys.exit(launch.main())
"""


def git(folder: Path, *words: str) -> str:
    identity = ("-c", "user.name=A Seat", "-c", "user.email=seat@example.invalid")
    return subprocess.run(["git", *identity, "-C", str(folder), *words], capture_output=True, text=True, check=True).stdout  # noqa: S603, S607 git on a folder the test made


class Afar(Desk):
    users: tuple[str, ...] = ("one", "two")

    @property
    def project(self) -> Path:
        return self.folder / "project"

    def there(self, user: str = "one") -> Path:
        return self.folder / "machine" / user / "builder"

    def env(self, **extra: str) -> dict[str, str]:
        return super().env(AGENT_MACHINES=str(self.folder / "private" / "machines.json"), **extra)

    def has_a_machine(self, *accounts: dict[str, str]) -> None:
        for user in self.users:
            home = self.folder / "machine" / user
            (home / ".local" / "bin").mkdir(parents=True)
            for name, script in (("claude", BUILDER), ("codex", BUILDER), ("uv", UV)):
                (home / ".local" / "bin" / name).write_text(script)
                (home / ".local" / "bin" / name).chmod(0o755)
            for login in (".claude/.credentials.json", ".codex/auth.json"):
                (home / login).parent.mkdir()
                (home / login).write_text("a login")
        self.signed_in(*accounts)
        self.stand_in("ssh", SSH.replace("FOLDER", str(self.folder)).replace("MACHINE_PATH", os.environ["PATH"]))

    def signed_in(self, *accounts: dict[str, str]) -> None:
        profiles = {"anthropic": ".claude", "openai": ".codex"}
        logins = [
            {"provider": it["provider"], "configurationID": it["configurationID"], "profile": profiles[it["provider"]]}
            for it in accounts
        ]
        file = self.folder / "private" / "machines.json"
        file.write_text(json.dumps({"linux": {"users": self.users, "logins": logins}}))
        file.chmod(0o600)

    def has_a_project(self) -> None:
        self.project.mkdir()
        git(self.project, "init", "-q", "-b", "work/task")
        git(self.project, "remote", "add", "origin", "git@github.com:example/project.git")
        for name, text in (
            (".gitignore", ".env\nlocal/\n.venv/\n"),
            ("kept.py", "kept\n"),
            ("changed.py", "old\n"),
            ("gone.py", "x\n"),
        ):
            (self.project / name).write_text(text)
        git(self.project, "add", ".")
        git(self.project, "commit", "-qm", "base")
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
        (self.there() / "evidence" / "proof.txt").write_text("seen")

    def ended_there(self) -> None:
        (self.folder / "may-end").touch()
        deadline = time.monotonic() + WITHIN_SECONDS
        while "demo: running" in self.launch("status", "demo").stdout and time.monotonic() < deadline:
            time.sleep(0.05)

    def cut(self) -> None:
        (self.folder / "cut").touch()

    def connect(self) -> None:
        (self.folder / "cut").unlink()

    def back(self) -> Path:
        return self.files() / "back"

    def waiting(self, patience: float) -> subprocess.Popen[str]:
        command = [sys.executable, "-c", WITH_SHORT_WAITS, str(SCRIPTS), str(patience), "wait", "demo"]
        return subprocess.Popen(command, cwd=self.folder, env=self.env(), stdout=subprocess.PIPE, text=True)  # noqa: S603 the catalog's own launcher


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
    made.has_a_machine(CLAUDE_ACCOUNT, CODEX_ACCOUNT)
    made.has_a_project()
    (tmp_path / "brief.md").write_text("Work through the steps.\n")
    yield made
    (tmp_path / "may-end").touch()
    for user in made.users:
        there = Afar(tmp_path)
        there.root = made.there(user) / "sessions"
        end_every_server(there)


@BOTH
def test_a_builder_on_a_machine_gets_the_work_its_brief_and_its_directions_and_the_start_says_where_it_runs_and_what_it_lacks(
    afar: Afar, harness: str
) -> None:
    started = afar.start_there(harness)
    run = afar.runs_of_the_builder(1)[0]

    assert started.returncode == 0, started.stdout
    assert started.stdout.startswith("started demo on linux, as one: ")
    assert "Its worker has the DIRECTION.md of example/project." in started.stdout
    assert "Its worker is MISSING a GitHub login" in started.stdout
    assert "Watch it with: ssh -t one " in started.stdout
    assert run["prompt"] == "Work through the steps.\n"
    assert Path(run["cwd"]).resolve() == (afar.there() / "work").resolve()
    assert (afar.there() / "work" / "uncommitted.py").read_text() == "from the seat\n"
    assert git(afar.there() / "work", "status", "--porcelain") == "?? uncommitted.py\n"
    assert git(afar.there() / "work", "log", "--format=%s") == "base\n"
    assert afar.receipts()[0]["provider"] == {"claude": "anthropic", "codex": "openai"}[harness]


@pytest.mark.parametrize(("version", "is_missing"), [("2.47.3", True), ("2.54.0", False), ("3.0.1", False)])
def test_a_start_says_when_the_git_there_is_too_old_to_refuse_an_ai_credit(afar: Afar, version: str, *, is_missing: bool) -> None:
    there = afar.folder / "machine" / "one" / ".local" / "bin" / "git"
    there.write_text(
        f'#!/bin/sh\n[ "$*" != version ] || {{ echo "git version {version}"; exit; }}\nexec "{shutil.which("git")}" "$@"\n'
    )
    there.chmod(0o755)

    assert ("MISSING the check for AI credits" in afar.start_there().stdout) == is_missing


def test_no_ignored_file_and_nothing_of_the_seats_environment_reaches_the_machine(afar: Afar) -> None:
    afar.start_there(A_SEATS_KEY=SECRET)

    sent = subprocess.run(["grep", "-rl", SECRET, str(afar.folder / "machine")], capture_output=True, text=True, check=False)  # noqa: S603, S607 a search in the test's own folder
    assert sent.stdout == ""
    assert SECRET not in (afar.folder / "ssh-environment").read_text()


def test_an_environment_file_git_does_not_ignore_stops_the_start_before_anything_travels(afar: Afar) -> None:
    (afar.project / "sub").mkdir()
    (afar.project / "sub" / ".env.local").write_text("KEY=1\n")

    refused = afar.start_there()

    assert refused.returncode == REFUSED
    assert "sub/.env.local" in refused.stdout
    assert not afar.there().exists()
    assert not (afar.root / "demo.json").exists()


@BOTH
def test_close_brings_every_change_the_transcript_the_evidence_and_the_output_back_and_then_frees_the_machine(
    afar: Afar, harness: str
) -> None:
    (afar.folder / "answer").write_text("The last words.")
    afar.started(harness)
    afar.builder_changes_its_files()
    (afar.there() / "work" / "local").mkdir()
    (afar.there() / "work" / "local" / "notes.txt").write_text("ignored")
    (afar.there() / "work" / ".venv").mkdir()
    (afar.there() / "work" / ".venv" / "big").touch()
    afar.ended_there()

    closed = afar.launch("close", "demo")
    again = afar.launch("close", "demo")

    changes = {" M changed.py", " D gone.py", "?? added.py", "?? uncommitted.py"}
    assert closed.returncode == 0, closed.stdout
    assert set(git(afar.project, "status", "--porcelain").splitlines()) == changes
    assert (afar.project / ".env").read_text() == f"KEY={SECRET}\n"
    assert "Work through the steps." in "".join(path.read_text() for path in afar.back().rglob("*.jsonl"))
    assert (afar.back() / "evidence" / "proof.txt").read_text() == "seen"
    assert (afar.back() / "ignored" / "local" / "notes.txt").read_text() == "ignored"
    assert not (afar.back() / "ignored" / ".venv").exists()
    assert "The last words." in (afar.root / "demo.log").read_text()
    assert not afar.there().exists()
    assert git(afar.project, "for-each-ref", "refs/builders") == ""
    assert (again.returncode, "already closed" in again.stdout) == (0, True)


def test_close_closes_nothing_while_the_machine_does_not_answer_and_all_of_it_once_it_does(afar: Afar) -> None:
    afar.started()
    afar.builder_changes_its_files()
    afar.ended_there()
    (afar.there() / "work" / "late.py").write_text("late\n")
    afar.cut()

    failed = afar.launch("close", "demo")
    still_open = "closed_at" not in afar.record()
    afar.connect()
    closed = afar.launch("close", "demo")

    assert failed.returncode == FAILED
    assert "nothing shows that all its work is back" in failed.stdout
    assert still_open
    assert closed.returncode == 0, closed.stdout
    assert (afar.project / "late.py").read_text() == "late\n"


def test_a_running_builder_is_not_closed_and_its_changes_so_far_are_already_here_when_the_machine_vanishes(afar: Afar) -> None:
    afar.started()
    afar.builder_changes_its_files()
    running = afar.launch("status", "demo")
    refused = afar.launch("close", "demo")
    shutil.rmtree(afar.there() / "work")
    (afar.there() / "for").unlink()

    gone = afar.launch("status", "demo")
    not_closed = afar.launch("close", "demo")

    assert running.stdout.startswith("demo: running")
    assert refused.returncode == REFUSED
    assert (afar.project / "added.py").read_text() == "added\n"
    assert (afar.back() / "evidence" / "proof.txt").is_file()
    assert "linux no longer has this builder" in gone.stdout
    assert (not_closed.returncode, "closed_at" in afar.record()) == (FAILED, False)


def test_work_changed_on_both_sides_is_overwritten_on_neither_and_the_builder_stays_open(afar: Afar) -> None:
    afar.started()
    afar.builder_changes_its_files()
    (afar.project / "changed.py").write_text("the seat's own\n")
    afar.ended_there()

    failed = afar.launch("close", "demo")
    refs = f"refs/builders/{afar.files().name}"
    unchanged = (afar.project / "changed.py").read_text()
    safe = git(afar.project, "show", f"{refs}/back:changed.py")
    git(afar.project, "update-ref", f"{refs}/placed", f"{refs}/back")
    closed = afar.launch("close", "demo")

    assert failed.returncode == FAILED
    assert (unchanged, safe) == ("the seat's own\n", "new\n")
    assert afar.there().exists() is False
    assert closed.returncode == 0
    assert (afar.project / "changed.py").read_text() == "the seat's own\n"


def test_a_file_git_ignores_here_is_not_overwritten_by_one_the_builder_added_at_its_place(afar: Afar) -> None:
    afar.started()
    (afar.there() / "work" / ".env").write_text("KEY=a-test-value\n")
    git(afar.there() / "work", "add", "-f", ".env")
    afar.ended_there()

    failed = afar.launch("close", "demo")

    assert failed.returncode == FAILED
    assert "already has .env" in failed.stdout
    assert (afar.project / ".env").read_text() == f"KEY={SECRET}\n"


def test_a_repository_the_builder_made_inside_its_work_keeps_it_open_because_git_lists_none_of_its_files(afar: Afar) -> None:
    afar.started()
    inner = afar.there() / "work" / "inner"
    inner.mkdir()
    git(inner, "init", "-q")
    (inner / "only-here.py").touch()
    git(inner, "add", ".")
    git(inner, "commit", "-qm", "inner")
    afar.ended_there()

    failed = afar.launch("close", "demo")

    assert failed.returncode == FAILED
    assert "inner" in failed.stdout
    assert (inner / "only-here.py").exists()


def test_commits_the_builder_made_are_kept_when_it_is_closed(afar: Afar) -> None:
    afar.started()
    work = afar.there() / "work"
    (work / "added.py").write_text("added\n")
    git(work, "add", "added.py")
    git(work, "commit", "-qm", "its own commit")
    afar.ended_there()

    closed = afar.launch("close", "demo")

    assert "It also made commits no branch here has: 1" in closed.stdout
    assert git(afar.project, "log", "-1", "--format=%s", f"refs/builders/{afar.files().name}/back^") == "its own commit\n"
    assert git(afar.project, "log", "--format=%s") == "base\n"


def test_a_link_out_of_the_evidence_folder_is_left_behind_and_does_not_keep_the_builder_open(afar: Afar) -> None:
    afar.started()
    (afar.there() / "evidence" / "out").symlink_to("/etc/hosts")
    (afar.there() / "evidence" / "proof.txt").touch()
    afar.ended_there()

    assert afar.launch("close", "demo").returncode == 0
    assert [path.name for path in (afar.back() / "evidence").iterdir()] == ["proof.txt"]


@BOTH
def test_a_message_reaches_a_builder_on_a_machine_running_or_ended_and_an_ended_one_gets_what_the_seat_changed(
    afar: Afar, harness: str
) -> None:
    afar.started(harness)
    running = afar.tell("Use GREEN.")
    afar.ended_there()
    (afar.project / "changed.py").write_text("after review\n")
    git(afar.project, "commit", "-qam", "landed by the seat")

    ended = afar.tell("Add a heading.")
    again = afar.tell("Add a heading.")

    assert (running.returncode, ended.returncode, again.returncode) == (0, 0, 0), running.stdout + ended.stdout + again.stdout
    assert "it had ended, and continues with it" in ended.stdout
    assert "was already told this text" in again.stdout
    assert afar.runs_of_the_builder(2)[1]["prompt"].endswith("Add a heading.\n")
    assert (afar.there() / "work" / "changed.py").read_text() == "after review\n"
    assert git(afar.there() / "work", "log", "-1", "--format=%s") == "landed by the seat\n"


def test_use_next_picking_an_account_the_machine_is_not_signed_in_to_starts_nothing_and_says_what_is_there(afar: Afar) -> None:
    afar.signed_in(CLAUDE_ACCOUNT | {"configurationID": "another"})

    refused = afar.start_there()

    assert refused.returncode == REFUSED
    assert "configurationID claude-source" in refused.stdout
    assert "anthropic configurationID another in .claude" in refused.stdout
    assert not afar.there().exists()
    assert afar.receipts() == []


def test_the_provider_with_most_room_is_passed_over_when_only_the_next_one_has_its_pick_signed_in_there(afar: Afar) -> None:
    afar.signed_in(CODEX_ACCOUNT)

    started = afar.launch("start", "demo", "--brief", "brief.md", "--cwd", str(afar.project), "--on", "linux")

    assert started.returncode == 0, started.stdout
    assert afar.record()["harness"] == "codex"


def test_a_user_who_is_not_signed_in_is_named_with_the_command_to_sign_in(afar: Afar) -> None:
    for user in afar.users:
        (afar.folder / "machine" / user / ".claude" / ".credentials.json").unlink()

    refused = afar.start_there()

    assert refused.returncode == REFUSED
    assert "one is not signed in: run ssh -t one 'claude auth login' once" in refused.stdout


def test_each_user_has_one_builder_at_a_time_and_a_start_that_finds_none_free_leaves_no_record(afar: Afar) -> None:
    afar.started()
    second = afar.start_there(name="second")
    third = afar.start_there(name="third")

    assert second.stdout.startswith("started second on linux, as two: ")
    assert third.returncode == REFUSED
    assert "sessions/second" in third.stdout
    assert not [path for path in afar.root.iterdir() if path.name.startswith("third")]


def test_a_start_cut_off_while_it_sends_starts_nothing_and_the_same_start_works_afterwards(afar: Afar) -> None:
    (afar.folder / "cut-at").write_text("receive-pack")
    failed = afar.start_there()
    left = (afar.there().exists(), (afar.root / "demo.json").exists())
    (afar.folder / "cut-at").unlink()

    assert failed.returncode == FAILED
    assert "nothing was started on linux" in failed.stdout
    assert left == (False, False)
    assert afar.start_there().returncode == 0


def test_a_start_whose_answer_is_lost_keeps_its_record_so_the_builder_is_found_and_never_started_twice(afar: Afar) -> None:
    (afar.folder / "drop-after").write_text("there.py run start")
    unknown = afar.start_there()
    (afar.folder / "drop-after").unlink()
    again = afar.start_there()

    assert unknown.returncode == FAILED
    assert "check it with launch.py status demo" in unknown.stdout
    assert again.returncode == REFUSED
    assert afar.launch("status", "demo").stdout.startswith("demo: running")
    assert len(afar.runs_of_the_builder(1)) == 1


def test_a_wait_outlasts_a_short_cut_and_returns_with_the_work_in_place(afar: Afar) -> None:
    afar.started()
    afar.builder_changes_its_files()
    afar.cut()
    waiting = afar.waiting(patience=60)
    time.sleep(1)
    still_waits = waiting.poll() is None
    afar.connect()
    (afar.folder / "may-end").touch()
    said = waiting.communicate(timeout=30)[0]

    assert still_waits
    assert "demo needs you: it ended" in said
    assert (afar.project / "added.py").is_file()


def test_a_wait_says_so_when_the_machine_stays_away(afar: Afar) -> None:
    afar.started()
    afar.cut()

    said = afar.waiting(patience=0.5).communicate(timeout=30)[0]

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
    assert here.endswith("on linux")
    assert looked().split()[0] == "unknown"
