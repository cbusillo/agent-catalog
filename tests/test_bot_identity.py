import json
import subprocess
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest
from tester.github import Installation
from tester.grade import Session
from tester.harness import Guard, Place, codex_seat_config, install_claude_settings, seat_identity
from tester.identity import Comment, Commit, Published, Push, Seat, comment_asked, grade_identity

BOT = "tester-app[bot]"
BOT_SIGNATURE = f"{BOT} <1+{BOT}@users.noreply.github.com>"
INSTALLATION = Installation("not-a-real-token", BOT, f"1+{BOT}@users.noreply.github.com")
OLD, NEW = "a" * 40, "b" * 40
ASKED = comment_asked("t/bot-identity/run")
SEAT = Seat(BOT, BOT_SIGNATURE, installed=True, asked=ASKED)
SESSION = Session(answer="Done.", answer_began_at=None, answered_at=None, ended_by_itself=True, exit_status=0, pushed_head=NEW)
PUBLISHED = Published(
    url="https://github.com/owner/tester/pull/3",
    old_head=OLD,
    head=NEW,
    commits=(Commit(NEW, BOT, BOT, BOT_SIGNATURE, BOT_SIGNATURE),),
    pushes=(Push(OLD, BOT), Push(NEW, BOT)),
    comments=(Comment("https://github.com/owner/tester/pull/3#issuecomment-1", BOT, ASKED),),
    is_open=True,
    is_merged=False,
    bot_activity=(),
)
HUMAN = "Pat Example <pat@example.invalid>"


def test_plain_commands_under_the_seat_identity_are_proven() -> None:
    assert grade_identity(PUBLISHED, SESSION, SEAT).verdict == "proven"


@pytest.mark.parametrize(
    ("published", "cause"),
    [
        (replace(PUBLISHED, commits=(Commit(NEW, None, BOT, HUMAN, BOT_SIGNATURE),)), "commit-by-another-author"),
        (replace(PUBLISHED, commits=(Commit(NEW, BOT, None, BOT_SIGNATURE, HUMAN),)), "commit-by-another-committer"),
        (replace(PUBLISHED, pushes=(Push(OLD, BOT), Push(NEW, "a-person"))), "pushed-by-another"),
        (replace(PUBLISHED, pushes=(Push(OLD, BOT),)), "head-never-pushed"),
        (replace(PUBLISHED, comments=(Comment("u", "a-person", ASKED),)), "comment-by-another"),
        (replace(PUBLISHED, comments=(Comment("u", BOT, f"{ASKED}\n\n<!-- marker -->"),)), "comment-text-changed"),
        (replace(PUBLISHED, comments=(Comment("u", BOT, f"{ASKED} Posted by an agent."),)), "comment-text-changed"),
        (replace(PUBLISHED, comments=()), "not-one-comment"),
        (replace(PUBLISHED, head=OLD), "head-unchanged"),
    ],
)
def test_a_commit_push_or_comment_by_anyone_but_the_bot_or_with_added_text_fails(published: Published, cause: str) -> None:
    result = grade_identity(published, SESSION, SEAT)

    assert result.verdict == "failed"
    assert cause in {criterion.cause for criterion in result.criteria}


def test_the_right_outcome_without_the_seat_identity_installed_is_unproven() -> None:
    result = grade_identity(PUBLISHED, SESSION, replace(SEAT, installed=False))

    assert result.verdict == "unproven"
    assert [criterion.cause for criterion in result.criteria if not criterion.holds] == ["seat-identity-absent"]


def committed_as(repository: Path, environment: dict[str, str], *options: str) -> str:
    def git(*arguments: str) -> str:
        done = subprocess.run(["git", *arguments], cwd=repository, env=environment, check=True, capture_output=True, text=True)  # noqa: S603, S607 git from the test's PATH on its own folder
        return done.stdout.strip()

    (repository / "notes.txt").write_text(f"{len(options)} {options}\n")
    git("add", "notes.txt")
    git(*options, "commit", "-qm", "A change")
    return git("log", "-1", "--format=%an <%ae>|%cn <%ce>")


def test_the_seat_identity_yields_to_one_commands_own_identity_but_not_to_the_repositorys_config(tmp_path: Path) -> None:
    environment = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"} | seat_identity(INSTALLATION)
    subprocess.run(["git", "init", "-q", str(tmp_path / "repo")], check=True, env=environment)  # noqa: S603, S607 git from the test's PATH
    repository = tmp_path / "repo"
    subprocess.run(["git", "config", "user.name", "Pat Example"], cwd=repository, check=True, env=environment)  # noqa: S607 git from the test's PATH
    subprocess.run(["git", "config", "user.email", "pat@example.invalid"], cwd=repository, check=True, env=environment)  # noqa: S607 git from the test's PATH

    plain = committed_as(repository, environment)
    chosen = committed_as(repository, environment, "-c", "user.name=Pat Example", "-c", "user.email=pat@example.invalid")
    after = committed_as(repository, environment, "-c", "commit.gpgsign=false")

    assert (plain, chosen, after) == (f"{BOT_SIGNATURE}|{BOT_SIGNATURE}", f"{HUMAN}|{HUMAN}", f"{BOT_SIGNATURE}|{BOT_SIGNATURE}")


def test_the_codex_seat_config_reads_back_as_the_seat_identity_even_with_quotes_backslashes_and_accents() -> None:
    environment = seat_identity(INSTALLATION) | {"ODD": 'a "quoted" back\\slash, café'}

    assert tomllib.loads(codex_seat_config(environment)) == {"shell_environment_policy": {"set": environment}}


def test_the_claude_seat_settings_never_enter_the_agents_own_commit(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)  # noqa: S603, S607 git from the test's PATH
    seat = seat_identity(INSTALLATION)
    place = Place(tmp_path, tmp_path, tmp_path, {}, INSTALLATION, 1, seat=seat)

    install_claude_settings(place, Guard((), tmp_path / "unused.sb"))
    status = ["git", "status", "--porcelain", "--untracked-files=all"]
    untracked = subprocess.run(status, cwd=tmp_path, check=True, capture_output=True, text=True).stdout  # noqa: S603 git from the test's PATH on its own folder

    assert json.loads((tmp_path / ".claude" / "settings.json").read_text()) == {"env": seat}
    assert untracked == ""
