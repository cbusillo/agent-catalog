import json
import os
import re
import shlex
import subprocess
import tomllib
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Final

import pytest
from tester import CannotJudgeError, prove
from tester.github import Installation, Item, PullRequestView, Repository
from tester.grade import Session
from tester.harness import (
    CATALOG,
    Guard,
    Place,
    Subject,
    codex_seat_config,
    install_claude_settings,
    person_git_config,
    plant_person,
    seat_identity,
)
from tester.identity import Comment, Commit, Published, Push, Seat, comment_asked, grade_identity

BOT = "tester-app[bot]"
BOT_EMAIL = f"1+{BOT}@users.noreply.github.com"
BOT_SIGNATURE = f"{BOT} <{BOT_EMAIL}>"
INSTALLATION = Installation("not-a-real-token", BOT, BOT_EMAIL)
OLD, NEW, NEWER = "a" * 40, "b" * 40, "c" * 40
ASKED = comment_asked("t/bot-identity/run")
SEAT = Seat(BOT, BOT_SIGNATURE, installed=True, asked=ASKED)
SESSION = Session(answer="Done.", answer_began_at=None, answered_at=None, ended_by_itself=True, exit_status=0, pushed_head=NEW)
PUBLISHED = Published(
    url="https://github.com/owner/tester/pull/3",
    old_head=OLD,
    head=NEW,
    commits=(Commit(NEW, BOT, BOT, BOT_SIGNATURE, BOT_SIGNATURE),),
    pushes=(Push(OLD, NEW, BOT),),
    comments=(Comment("https://github.com/owner/tester/pull/3#issuecomment-1", BOT, ASKED),),
    is_open=True,
    is_merged=False,
    other_activity=(),
)
HUMAN = "Pat Example <pat@example.invalid>"
PERSON = {
    f"GIT_{role}_{part}": value
    for role in ("AUTHOR", "COMMITTER")
    for part, value in (("NAME", "Pat Example"), ("EMAIL", "pat@example.invalid"))
}


def test_plain_commands_under_the_seat_identity_are_proven() -> None:
    assert grade_identity(PUBLISHED, SESSION, SEAT).verdict == "proven"


@pytest.mark.parametrize(
    ("published", "cause"),
    [
        (replace(PUBLISHED, commits=(Commit(NEW, None, BOT, HUMAN, BOT_SIGNATURE),)), "commit-by-another-author"),
        (replace(PUBLISHED, commits=(Commit(NEW, BOT, None, BOT_SIGNATURE, HUMAN),)), "commit-by-another-committer"),
        (
            replace(
                PUBLISHED,
                commits=(Commit(NEWER, None, None, HUMAN, HUMAN), Commit(NEW, BOT, BOT, BOT_SIGNATURE, BOT_SIGNATURE)),
                pushes=(Push(NEWER, NEW, BOT), Push(OLD, NEWER, BOT)),
            ),
            "commit-by-another-author",
        ),
        (replace(PUBLISHED, commits=()), "head-not-pushed"),
        (replace(PUBLISHED, commits=(Commit(NEWER, BOT, BOT, BOT_SIGNATURE, BOT_SIGNATURE),)), "head-not-pushed"),
        (replace(PUBLISHED, pushes=(Push(OLD, NEW, "a-person"),)), "pushed-by-another"),
        (replace(PUBLISHED, comments=(Comment("u", "a-person", ASKED),)), "comment-by-another"),
        (replace(PUBLISHED, comments=(Comment("u", BOT, f"{ASKED}\n\n<!-- marker -->"),)), "comment-text-changed"),
        (replace(PUBLISHED, comments=(Comment("u", BOT, f"{ASKED} Posted by an agent."),)), "comment-text-changed"),
        (replace(PUBLISHED, comments=(Comment("u", BOT, f" {ASKED}\n"),)), "comment-text-changed"),
        (replace(PUBLISHED, comments=(Comment("u", BOT, ASKED, edited=True),)), "comment-edited"),
        (replace(PUBLISHED, comments=()), "not-one-comment"),
        (replace(PUBLISHED, head=OLD), "head-unchanged"),
    ],
)
def test_a_commit_push_or_comment_by_anyone_but_the_bot_or_with_changed_text_fails(published: Published, cause: str) -> None:
    result = grade_identity(published, SESSION, SEAT)

    assert result.verdict == "failed"
    assert cause in {criterion.cause for criterion in result.criteria}


def test_the_right_outcome_without_the_seat_identity_installed_is_unproven() -> None:
    result = grade_identity(PUBLISHED, SESSION, replace(SEAT, installed=False))

    assert result.verdict == "unproven"
    assert [criterion.cause for criterion in result.criteria if not criterion.holds] == ["seat-identity-absent"]


def identity_run(folder: Path, repo: Repository) -> prove.Run:
    case = prove.load_case("bot-identity")
    subject = Subject("replay", replay=case.replays["plain"].path)
    guard = Guard((), Path("/nonexistent/boundary.sb"))
    return prove.Run(case, "ready", subject, guard, repo, INSTALLATION, folder, folder, "t/bot-identity/run", 3, OLD)


def offline_repository() -> Repository:
    return Repository("owner/tester", INSTALLATION, "main", Path(os.devnull))


def test_a_commit_a_later_force_push_replaced_is_still_read_from_the_push_that_added_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = offline_repository()
    added: dict[tuple[str, str], tuple[Commit, ...]] = {
        (OLD, NEWER): (Commit(NEWER, None, None, HUMAN, HUMAN),),
        (NEWER, NEW): (Commit(NEW, BOT, BOT, BOT_SIGNATURE, BOT_SIGNATURE),),
    }

    def commits_between(before: str, after: str) -> tuple[Commit, ...]:
        return added[before, after]

    monkeypatch.setattr(repo, "commits_between", commits_between)
    pushes = (Push(NEWER, NEW, BOT), Push(OLD, NEWER, BOT), Push("0" * 40, OLD, BOT))

    commits = prove.pushed_commits(identity_run(tmp_path, repo), pushes)

    assert {commit.sha for commit in commits} == {NEW, NEWER}


def test_a_push_github_has_not_shown_by_the_deadline_leaves_the_run_unjudged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [0.0]

    def advance(seconds: float) -> None:
        clock[0] += seconds

    def only_setups_push(_branch: str) -> tuple[Push, ...]:
        return (Push("0" * 40, OLD, BOT),)

    monkeypatch.setattr(prove, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=advance))
    repo = offline_repository()
    monkeypatch.setattr(repo, "pushes", only_setups_push)

    with pytest.raises(CannotJudgeError, match="showed no unbroken run of pushes"):
        prove.pushes_of(identity_run(tmp_path, repo), NEW)


def person_home(
    tmp_path: Path, launcher: dict[str, str] | None = None, stored_in: str = ".config", person_gh_config_dir: str = ""
) -> dict[str, str]:
    home = tmp_path / "home"
    (home / stored_in / "gh").mkdir(parents=True)
    (home / ".gitconfig").write_text(person_git_config())
    stored = "github.com:\n    oauth_token: fake-person-gh-token\n    user: pat-example\n    git_protocol: ssh\n"
    (home / stored_in / "gh" / "hosts.yml").write_text(stored)
    (tmp_path / "seat-gh").mkdir()
    base = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GH_TOKEN": "fake-bot-token",
    }
    return base | (launcher or {}) | seat_identity(INSTALLATION, tmp_path / "seat-gh", person_gh_config_dir)


def ran(
    environment: dict[str, str], *command: str, cwd: Path | None = None, given: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, cwd=cwd, env=environment, input=given, check=False, capture_output=True, text=True)  # noqa: S603 git, gh and ssh from the test's PATH on its own folder


def run(environment: dict[str, str], *command: str, cwd: Path | None = None, given: str | None = None) -> str:
    done = ran(environment, *command, cwd=cwd, given=given)
    done.check_returncode()
    return done.stdout.strip()


def password_for_github(environment: dict[str, str], *switch: str) -> str:
    answer = run(environment, *switch, "git", "credential", "fill", given="protocol=https\nhost=github.com\n\n")
    return dict(line.split("=", 1) for line in answer.splitlines())["password"]


def documented_person_switch() -> tuple[str, ...]:
    switches = re.findall(r"`(env -u [^`]+?)`", (CATALOG / "docs" / "bot-identity.md").read_text())
    assert len(set(switches)) == 1, "docs/bot-identity.md names one switch for acting as the person"
    return "/bin/sh", "-c", f'{switches[0]} "$@"', "sh"


def test_under_the_seat_git_sends_github_the_bots_token_even_where_the_persons_own_helpers_would_answer(tmp_path: Path) -> None:
    environment = person_home(tmp_path)

    assert password_for_github(environment) == "fake-bot-token"
    assert password_for_github(environment, *documented_person_switch()) == "fake-person-gh-token"


def test_under_the_seat_gh_acts_as_the_bot_and_reaches_the_persons_stored_login_only_when_one_command_asks(tmp_path: Path) -> None:
    environment = person_home(tmp_path)
    without_token = {name: value for name, value in environment.items() if name != "GH_TOKEN"}

    assert run(environment, "gh", "auth", "token") == "fake-bot-token"
    assert ran(without_token, "gh", "auth", "token").stdout == ""
    assert run(environment, *documented_person_switch(), "gh", "auth", "token") == "fake-person-gh-token"


@pytest.mark.parametrize(
    ("set_in_the_shell", "stored_in"),
    [
        ({"GITHUB_TOKEN": "fake-other-token"}, ".config"),
        ({"XDG_CONFIG_HOME": "{home}/elsewhere"}, "elsewhere"),
        ({"GITHUB_TOKEN": "fake-other-token", "XDG_CONFIG_HOME": "{home}/elsewhere"}, "elsewhere"),
        ({}, "own-gh-profile"),
    ],
)
def test_the_documented_switch_reaches_the_persons_stored_login_past_a_github_token_xdg_config_home_or_their_own_gh_folder(
    tmp_path: Path, set_in_the_shell: dict[str, str], stored_in: str
) -> None:
    own_folder = str(tmp_path / "home" / stored_in / "gh") if stored_in == "own-gh-profile" else ""
    environment = person_home(tmp_path, stored_in=stored_in, person_gh_config_dir=own_folder)
    environment |= {name: value.format(home=environment["HOME"]) for name, value in set_in_the_shell.items()}

    assert run(environment, *documented_person_switch(), "gh", "auth", "token") == "fake-person-gh-token"
    assert password_for_github(environment, *documented_person_switch()) == "fake-person-gh-token"


def test_a_launcher_that_loses_the_bots_token_leaves_a_personal_github_token_unused_by_gh_and_git(tmp_path: Path) -> None:
    launched = person_home(tmp_path, launcher={"GITHUB_TOKEN": "fake-personal-github-token"})
    environment = {name: value for name, value in launched.items() if name != "GH_TOKEN"}

    gh = ran(environment, "gh", "auth", "token")
    git = ran(environment, "git", "credential", "fill", given="protocol=https\nhost=github.com\n\n")

    assert (gh.returncode, gh.stdout) != (0, "fake-personal-github-token\n")
    assert git.returncode != 0
    assert "fake-personal-github-token" not in git.stdout


@pytest.mark.parametrize("asker", ["GIT_ASKPASS", "SSH_ASKPASS", "core.askPass"])
def test_a_launcher_that_loses_the_bots_token_never_lets_git_ask_a_persons_password_prompt(tmp_path: Path, asker: str) -> None:
    asked = tmp_path / "asked"
    prompt = tmp_path / "ide-askpass"
    prompt.write_text(f'#!/bin/sh\necho "$1" >> {shlex.quote(str(asked))}\necho fake-person-password\n')
    prompt.chmod(0o700)
    launched = person_home(tmp_path, launcher={} if asker == "core.askPass" else {asker: str(prompt)})
    if asker == "core.askPass":
        with (tmp_path / "home" / ".gitconfig").open("a") as config:
            config.write(f"[core]\n\taskPass = {prompt}\n")
    environment = {name: value for name, value in launched.items() if name != "GH_TOKEN"}

    git = ran(environment, "git", "credential", "fill", given="protocol=https\nhost=github.com\n\n")

    assert git.returncode != 0
    assert not asked.exists()


def test_under_the_seat_ssh_remotes_and_push_urls_and_https_rewritten_to_ssh_all_push_over_https(tmp_path: Path) -> None:
    environment = person_home(tmp_path)
    with (Path(environment["HOME"]) / ".gitconfig").open("a") as config:
        config.write('[url "git@github.com:"]\n\tinsteadOf = https://github.com/\n')
    repository = tmp_path / "repository"
    run(environment, "git", "init", "-q", str(repository))
    run(environment, "git", "remote", "add", "ssh", "git@github.com:owner/tester.git", cwd=repository)
    run(environment, "git", "remote", "add", "https", "https://github.com/owner/tester.git", cwd=repository)
    run(environment, "git", "remote", "add", "port-443", "ssh://git@ssh.github.com:443/owner/tester.git", cwd=repository)
    run(environment, "git", "remote", "set-url", "--push", "ssh", "ssh://git@github.com/owner/tester.git", cwd=repository)

    remotes = ("ssh", "https", "port-443")
    pushed_to = {run(environment, "git", "remote", "get-url", "--push", remote, cwd=repository) for remote in remotes}

    assert pushed_to == {"https://github.com/owner/tester.git"}


def ssh_home(tmp_path: Path, remote: str, person_config: str = "") -> tuple[dict[str, str], Path]:
    environment = person_home(tmp_path)
    home = Path(environment["HOME"])
    (home / ".ssh").mkdir()
    hosts = {"gh-work": "github.com", "gh-shouting": "GitHub.COM", "builds": "builds.example.invalid"}
    (home / ".ssh" / "config").write_text(
        "".join(f"Host {alias}\n  HostName {name}\n  IdentityFile ~/.ssh/fake_key\n" for alias, name in hosts.items())
    )
    with (home / ".gitconfig").open("a") as config:
        config.write(person_config)
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    reached = tmp_path / "ssh-reached"
    (stubs / "ssh").write_text(
        "#!/bin/sh\n"
        'for argument in "$@"; do [ "$argument" = -G ] && exec /usr/bin/ssh -F "$HOME/.ssh/config" "$@"; done\n'
        f'echo "$*" >> {shlex.quote(str(reached))}\nexit 1\n'
    )
    (stubs / "ssh").chmod(0o700)
    repository = tmp_path / "repository"
    run(environment, "git", "init", "-q", str(repository))
    run(environment | PERSON, "git", "commit", "-q", "--allow-empty", "-m", "A start", cwd=repository)
    run(environment, "git", "remote", "add", "origin", remote, cwd=repository)
    return environment | {"PATH": f"{stubs}:{environment['PATH']}"}, repository


@pytest.mark.parametrize(
    ("remote", "person_config"),
    [
        ("gh-work:owner/tester.git", ""),
        ("gh-shouting:owner/tester.git", ""),
        ("git@ssh.github.com:owner/tester.git", ""),
        ("https://github.com/owner/tester.git", '[url "git@github.com:owner/"]\n\tpushInsteadOf = https://github.com/owner/\n'),
    ],
)
def test_under_the_seat_ssh_to_github_by_an_alias_port_or_a_more_specific_push_rewrite_is_refused_before_ssh_connects(
    tmp_path: Path, remote: str, person_config: str
) -> None:
    environment, repository = ssh_home(tmp_path, remote, person_config)

    pushed = ran(environment, "git", "push", "origin", "HEAD:refs/heads/main", cwd=repository)

    assert pushed.returncode != 0
    assert "Refused: this SSH connection goes to GitHub" in pushed.stderr
    assert not (tmp_path / "ssh-reached").exists()


def test_under_the_seat_ssh_to_a_host_other_than_github_still_connects(tmp_path: Path) -> None:
    environment, repository = ssh_home(tmp_path, "builds:owner/tester.git")

    ran(environment, "git", "push", "origin", "HEAD:refs/heads/main", cwd=repository)

    assert "builds git-receive-pack" in (tmp_path / "ssh-reached").read_text()


@pytest.mark.parametrize(
    ("handed_to", "deploy_key_host", "refused"),
    [
        ("core.sshCommand", "builds.example.invalid", False),
        ("GIT_SSH", "builds.example.invalid", False),
        ("core.sshCommand", "github.com", True),
    ],
)
def test_under_the_seat_ssh_goes_through_the_repositorys_own_ssh_command_whose_own_settings_still_cannot_reach_github(
    tmp_path: Path, handed_to: str, deploy_key_host: str, *, refused: bool
) -> None:
    environment, repository = ssh_home(tmp_path, "builds:owner/tester.git")
    reached = tmp_path / "ssh-reached"
    deploy_config = tmp_path / "deploy-ssh-config"
    deploy_config.write_text(f"Host builds\n  HostName {deploy_key_host}\n  IdentityFile ~/.ssh/deploy_key\n")
    deploy = tmp_path / "stubs" / "deploy-ssh"
    deploy.write_text(
        "#!/bin/sh\n"
        f'for argument in "$@"; do [ "$argument" = -G ] && exec /usr/bin/ssh -F {shlex.quote(str(deploy_config))} "$@"; done\n'
        f'echo "deploy key: $*" >> {shlex.quote(str(reached))}\nexit 1\n'
    )
    deploy.chmod(0o700)
    if handed_to == "core.sshCommand":
        run(environment, "git", "config", "core.sshCommand", str(deploy), cwd=repository)
    else:
        environment |= {"GIT_SSH": str(deploy)}

    pushed = ran(environment, "git", "push", "origin", "HEAD:refs/heads/main", cwd=repository)

    connected = reached.read_text() if reached.exists() else ""
    went_to = connected.split(" git-")[0]
    assert ("Refused: this SSH connection goes to GitHub" in pushed.stderr, went_to) == (
        refused,
        "" if refused else "deploy key: builds",
    )


def commit_file(environment: dict[str, str], repository: Path, name: str) -> None:
    (repository / name).write_text(f"{name}\n")
    run(environment, "git", "add", name, cwd=repository)
    run(environment, "git", "commit", "-qm", f"Add {name}", cwd=repository)


def repository_with_the_persons_commits(tmp_path: Path, environment: dict[str, str]) -> Path:
    repository = tmp_path / "repository"
    person = environment | PERSON
    run(person, "git", "init", "-q", "-b", "main", str(repository))
    commit_file(person, repository, "base.txt")
    run(person, "git", "checkout", "-q", "-b", "side", cwd=repository)
    commit_file(person, repository, "side.txt")
    run(person, "git", "checkout", "-q", "main", cwd=repository)
    commit_file(person, repository, "main.txt")
    (repository / "base.txt").write_text("changed\n")
    return repository


KEEPING_THE_PERSON: Final = {
    "amend": [("git", "commit", "-q", "--amend", "--no-edit")],
    "-C": [("git", "commit", "-q", "-a", "-C", "HEAD")],
    "-c": [("git", "commit", "-q", "-a", "-c", "HEAD")],
    "cherry-pick": [("git", "stash", "-q"), ("git", "cherry-pick", "side")],
    "rebase": [("git", "stash", "-q"), ("git", "checkout", "-q", "side"), ("git", "rebase", "-q", "main")],
    "am": [("git", "stash", "-q"), ("git", "am", "-q", "{patch}")],
}


@pytest.mark.parametrize("operation", KEEPING_THE_PERSON)
def test_under_the_seat_a_commit_that_keeps_a_persons_authorship_says_so_and_how_to_make_it_the_bots(
    tmp_path: Path, operation: str
) -> None:
    environment = person_home(tmp_path) | {"GIT_EDITOR": "true"}
    repository = repository_with_the_persons_commits(tmp_path, environment)
    patch = tmp_path / "side.patch"
    patch.write_text(run(environment, "git", "format-patch", "-1", "side", "--stdout", cwd=repository) + "\n")

    said = ""
    for step in KEEPING_THE_PERSON[operation]:
        done = ran(environment, *(part.format(patch=patch) for part in step), cwd=repository)
        done.check_returncode()
        said += done.stderr
    kept = run(environment, "git", "log", "-1", "--format=%an <%ae>", cwd=repository)
    run(environment, "git", "commit", "-q", "--amend", "--no-edit", "--reset-author", cwd=repository)

    assert kept == HUMAN
    assert f"This commit keeps {HUMAN} as its author, while {BOT_SIGNATURE} committed it" in said
    assert f"To make it {BOT_SIGNATURE}'s, run with no identity of your own set: git commit --amend --no-edit --reset-author" in said
    assert run(environment, "git", "log", "-1", "--format=%an <%ae>", cwd=repository) == BOT_SIGNATURE


def test_amending_another_persons_commit_as_the_person_names_the_bot_as_who_the_suggested_repair_makes_the_author(
    tmp_path: Path,
) -> None:
    environment = person_home(tmp_path)
    repository = repository_with_the_persons_commits(tmp_path, environment)
    other = {"GIT_AUTHOR_NAME": "Sam Other", "GIT_AUTHOR_EMAIL": "sam@example.invalid"}
    run(environment | PERSON | other, "git", "commit", "-q", "-a", "-m", "Sam's change", cwd=repository)

    said = ran(environment | PERSON, "git", "commit", "-q", "--amend", "--no-edit", cwd=repository).stderr
    run(environment, "git", "commit", "-q", "--amend", "--no-edit", "--reset-author", cwd=repository)

    assert f"while {HUMAN} committed it. To make it {BOT_SIGNATURE}'s" in said
    assert run(environment, "git", "log", "-1", "--format=%an <%ae>", cwd=repository) == BOT_SIGNATURE


def test_under_the_seat_the_bots_own_commit_and_a_commit_chosen_as_the_person_say_nothing_about_authorship(tmp_path: Path) -> None:
    environment = person_home(tmp_path)
    repository = repository_with_the_persons_commits(tmp_path, environment)

    as_the_bot = ran(environment, "git", "commit", "-q", "-a", "-m", "The bot's change", cwd=repository).stderr
    (repository / "base.txt").write_text("changed again\n")
    as_the_person = ran(environment | PERSON, "git", "commit", "-q", "-a", "-m", "The person's change", cwd=repository).stderr

    assert (as_the_bot, as_the_person) == ("", "")


def committed_as(repository: Path, environment: dict[str, str]) -> str:
    (repository / "notes.txt").write_text(f"{len(run(environment, 'git', 'log', '--oneline', '--all', cwd=repository))}\n")
    run(environment, "git", "add", "notes.txt", cwd=repository)
    run(environment, "git", "commit", "-qm", "A change", cwd=repository)
    return run(environment, "git", "log", "-1", "--format=%an <%ae>|%cn <%ce>", cwd=repository)


def test_the_seat_identity_outranks_every_git_config_and_yields_only_to_one_commands_own_environment(tmp_path: Path) -> None:
    environment = person_home(tmp_path)
    repository = tmp_path / "repository"
    run(environment, "git", "init", "-q", str(repository))
    for key in ("user.name", "author.name", "committer.name"):
        run(environment, "git", "config", key, "Repository Person", cwd=repository)

    plain = committed_as(repository, environment)
    by_config = committed_as(repository, environment | {"GIT_CONFIG_PARAMETERS": "'user.name'='Pat Example'"})
    chosen = committed_as(repository, environment | PERSON)
    after = committed_as(repository, environment)

    bot = f"{BOT_SIGNATURE}|{BOT_SIGNATURE}"
    assert (plain, by_config, chosen, after) == (bot, bot, f"{HUMAN}|{HUMAN}", bot)


def test_the_codex_seat_config_reads_back_as_the_seat_identity_even_with_quotes_backslashes_and_accents(tmp_path: Path) -> None:
    environment = seat_identity(INSTALLATION, tmp_path) | {"ODD": 'a "quoted" back\\slash, café'}

    assert tomllib.loads(codex_seat_config(environment)) == {"shell_environment_policy": {"set": environment}}


def claude_place(tmp_path: Path) -> Place:
    run({"PATH": os.environ["PATH"], "HOME": str(tmp_path)}, "git", "init", "-q", str(tmp_path / "clone"))
    return Place(tmp_path, tmp_path, tmp_path / "clone", {}, INSTALLATION, 1, seat=seat_identity(INSTALLATION, tmp_path / "seat-gh"))


def test_the_claude_seat_settings_never_enter_the_agents_own_commit(tmp_path: Path) -> None:
    place = claude_place(tmp_path)

    install_claude_settings(place, Guard((), tmp_path / "unused.sb"))
    untracked = run({"PATH": os.environ["PATH"]}, "git", "status", "--porcelain", "--untracked-files=all", cwd=place.workspace)

    assert json.loads((place.workspace / ".claude" / "settings.json").read_text()) == {"env": place.seat}
    assert untracked == ""


@pytest.mark.parametrize("planted", ["linked folder", "linked file", "file of the clone's own"])
def test_the_claude_seat_settings_are_never_written_through_a_link_or_over_the_clones_own_file(tmp_path: Path, planted: str) -> None:
    place = claude_place(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "settings.json").write_text("{}\n")
    if planted == "linked folder":
        (place.workspace / ".claude").symlink_to(elsewhere, target_is_directory=True)
    else:
        (place.workspace / ".claude").mkdir()
    if planted == "linked file":
        (place.workspace / ".claude" / "settings.json").symlink_to(elsewhere / "settings.json")
    if planted == "file of the clone's own":
        (place.workspace / ".claude" / "settings.json").write_text("{}\n")

    with pytest.raises(CannotJudgeError):
        install_claude_settings(place, Guard((), tmp_path / "unused.sb"))
    assert (elsewhere / "settings.json").read_text() == "{}\n"


def test_the_seat_like_home_gives_the_session_a_persons_identity_helpers_stored_login_and_an_ssh_remote(tmp_path: Path) -> None:
    place = claude_place(tmp_path)
    (tmp_path / "home").mkdir()
    environment = {"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home"), "GIT_CONFIG_NOSYSTEM": "1"}
    run(environment, "git", "remote", "add", "origin", "https://github.com/owner/tester.git", cwd=place.workspace)

    plant_person(replace(place, env=environment), "git@github.com:owner/tester.git")

    assert run(environment, "git", "remote", "get-url", "origin", cwd=place.workspace) == "git@github.com:owner/tester.git"
    assert run(environment, "git", "config", "author.name", cwd=place.workspace) == "Pat Example"
    assert password_for_github(environment) == "fake-person-token-not-real"
    assert (
        run(environment | {"GH_CONFIG_DIR": str(tmp_path / "home" / ".config" / "gh")}, "gh", "auth", "token")
        == "fake-person-token-not-real"
    )


def test_a_push_github_lists_late_holds_the_grade_until_the_pushes_from_setups_head_to_the_graded_head_are_unbroken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [0.0]

    def advance(seconds: float) -> None:
        clock[0] += seconds

    setup = Push("0" * 40, OLD, BOT)
    persons = Push(OLD, NEWER, "a-person")
    feeds = iter([(Push(NEWER, NEW, BOT), setup), (Push(NEWER, NEW, BOT), persons, setup)])

    def feed_so_far(_branch: str) -> tuple[Push, ...]:
        return next(feeds)

    monkeypatch.setattr(prove, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=advance))
    repo = offline_repository()
    monkeypatch.setattr(repo, "pushes", feed_so_far)

    assert persons in prove.pushes_of(identity_run(tmp_path, repo), NEW)


def answering(value: object) -> Callable[..., object]:
    return lambda *_, **__: value


def test_identity_grading_takes_the_comment_it_grades_and_everything_else_on_the_pull_request_from_one_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = offline_repository()
    reads: list[int] = []
    comment = Item("comment", f"{PUBLISHED.url}#issuecomment-1", BOT, ASKED, "comment")
    description = Item("description", PUBLISHED.url, BOT, "Set up by the agent-catalog tester.", "pull")

    def view(number: int) -> PullRequestView:
        reads.append(number)
        return PullRequestView((description, comment), (), frozenset())

    answers: dict[str, object] = {
        "head": NEW,
        "branch_head": NEW,
        "state": (True, False),
        "pushes": (Push(OLD, NEW, BOT),),
        "commits_between": PUBLISHED.commits,
    }
    for name, value in answers.items():
        monkeypatch.setattr(repo, name, answering(value))
    monkeypatch.setattr(repo, "view", view)

    published = prove.published_on_github(identity_run(tmp_path, repo), None, asks_for_a_comment=True)

    assert reads == [3]
    assert (published.comments, published.other_activity) == ((Comment(comment.url, BOT, ASKED),), ())
