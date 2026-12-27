import os
import signal
import sys
from pathlib import Path
from typing import Final, NoReturn

from gh_as_bot.stop import StoppedError
lazy from gh_as_bot.login import bot_token
lazy from gh_as_bot.text import posted_texts, refuse_broken

NOT_A_LOGIN: Final = "not-a-login-agent-catalog-refuses-this"
ASKS_FOR_HELP: Final = frozenset({"help", "--help", "-h", "version", "--version", "completion"})
GIT_ASKS: Final = ["auth", "git-credential"]
GIT_STOPS_ASKING: Final = "quit=1\n"
LAUNCHER_HEAD: Final = 4096
SESSION_TOKENS: Final = frozenset({"GH_TOKEN", "GITHUB_TOKEN"})
FOLDER_WITH_NO_LOGINS: Final = "/var/empty"


def let_a_closed_pipe_end_the_real_gh() -> None:
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)


def is_this_program(candidate: Path) -> bool:
    with candidate.open("rb") as file:
        return __name__.encode() in file.read(LAUNCHER_HEAD)


def real_gh() -> Path:
    for folder in os.get_exec_path():
        candidate = Path(folder, "gh")
        if candidate.is_file() and os.access(candidate, os.R_OK | os.X_OK) and not is_this_program(candidate):
            return candidate
    not_found = "the real gh is not on PATH"
    raise StoppedError(not_found, "Install GitHub's gh, or put its folder back on PATH.")


def is_git_asking_for_the_login(arguments: list[str]) -> bool:
    return arguments == [*GIT_ASKS, "get"]


def needs_no_login(arguments: list[str]) -> bool:
    if not arguments or arguments[0] in ASKS_FOR_HELP or arguments[-1] == "-h" or "--help" in arguments:
        return True
    return arguments[:2] == GIT_ASKS and not is_git_asking_for_the_login(arguments)


def lists_every_login(arguments: list[str]) -> bool:
    return arguments[:2] == ["auth", "status"]


def is_one_command_as_the_person() -> bool:
    chosen = os.environ.get("GH_CONFIG_DIR")
    is_the_persons = chosen is not None and chosen == os.environ.get("PERSON_GH_CONFIG_DIR")
    return is_the_persons and SESSION_TOKENS.isdisjoint(os.environ)


def login_for(arguments: list[str]) -> dict[str, str]:
    if needs_no_login(arguments):
        return {"GH_TOKEN": NOT_A_LOGIN, "GITHUB_TOKEN": ""}
    refuse_broken(posted_texts(arguments))
    if is_one_command_as_the_person():
        return {}
    as_the_bot = {"GH_TOKEN": bot_token(), "GITHUB_TOKEN": "", "GH_PATH": str(Path(sys.argv[0]).absolute())}
    return as_the_bot | {"GH_CONFIG_DIR": FOLDER_WITH_NO_LOGINS} if lists_every_login(arguments) else as_the_bot


def become_the_real_gh(arguments: list[str]) -> NoReturn:
    real = real_gh()
    environment = os.environ | login_for(arguments)
    try:
        os.execve(real, ["gh", *arguments], environment)  # noqa: S606 no shell may read the arguments again
    except OSError as error:
        what_failed = f"the real gh could not be started ({error.strerror})"
        raise StoppedError(what_failed, "Check that gh --version works outside this session.") from error


def main() -> NoReturn:
    let_a_closed_pipe_end_the_real_gh()
    arguments = sys.argv[1:]
    try:
        become_the_real_gh(arguments)
    except StoppedError as error:
        if is_git_asking_for_the_login(arguments):
            sys.stdout.write(GIT_STOPS_ASKING)
        sys.exit(f"agent-catalog's gh stopped this command before GitHub's gh started: {error}")
