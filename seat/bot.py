# ruff: noqa: INP001 (start.py and as-bot load this module from its own folder, which is not a package)
import contextlib
import fcntl
import os
import signal
import sys
from collections.abc import Generator
from pathlib import Path
from typing import Final, NoReturn

SEAT: Final = Path(__file__).resolve().parent
sys.path.append(str(SEAT.parent / "skills" / "launch" / "scripts"))

from launch import (  # noqa: E402 the launch skill's own script, found through the line above
    RefusedError,
    UnavailableError,
    environment_in,
    said_by,
    say,
    seat_root,
)

SET_UP_SECONDS: Final = 300
NOT_PART_OF_THE_BOT: Final = "start.py"
STOPPED_BEFORE_THE_COMMAND: Final = 125
CANNOT_BE_RUN: Final = 126
NOT_FOUND: Final = 127
IGNORED_BY_PYTHON: Final = (signal.SIGPIPE, signal.SIGXFSZ)


def is_current(settings: Path) -> bool:
    written = settings.stat().st_mtime
    sources = [path for path in SEAT.rglob("*") if path.is_file() and path.suffix != ".pyc" and path.name != NOT_PART_OF_THE_BOT]
    return f"{SEAT}/" in settings.read_text() and all(source.stat().st_mtime <= written for source in sources)


def make_private(folder: Path) -> None:
    for missing in reversed([place for place in (folder, *folder.parents) if not place.exists()]):
        missing.mkdir(mode=0o700, exist_ok=True)


@contextlib.contextmanager
def one_set_up_at_a_time(root: Path) -> Generator[None]:
    descriptor = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def set_up(folder: Path, app_env: str, person_gh_config_dir: str) -> None:
    say(f"Setting up the bot's gh and git in {folder}.")
    options = ["--folder", str(folder), "--app-env", app_env, "--person-gh-config-dir", person_gh_config_dir]
    said_by("seat/set-up.py", [sys.executable, str(SEAT / "set-up.py"), *options], SET_UP_SECONDS)


def bot_environment(folder: Path, app_env: str | None) -> dict[str, str]:
    settings = folder / "claude.json"
    if app_env is None and not settings.is_file():
        message = (
            f"there is no bot in {folder} yet. Run claude-catalog or codex-catalog once with --app-env FILE, the file that sets "
            "GITHUB_APP_ID, GITHUB_APP_INSTALLATION_ID and GITHUB_APP_PRIVATE_KEY_PATH"
        )
        raise RefusedError(message)
    make_private(folder.parent)
    with one_set_up_at_a_time(folder.parent):
        if app_env is not None:
            set_up(folder, app_env, os.environ.get("GH_CONFIG_DIR", ""))
        elif not is_current(settings):
            recorded = environment_in(settings)
            set_up(folder, recorded["AGENT_GITHUB_APP_ENV"], recorded["PERSON_GH_CONFIG_DIR"])
        return environment_in(settings)


def act_as_the_bot_from_here_on(environment: dict[str, str]) -> None:
    os.environ.update(environment)
    os.environ["PATH"] = f"{environment['AGENT_GH_FOLDER']}{os.pathsep}{os.environ['PATH']}"


def stopped(why: str, exit_code: int) -> NoReturn:
    sys.stderr.write(f"as-bot: {why}.\n")
    sys.exit(exit_code)


def become(command: list[str]) -> NoReturn:
    for ignored in IGNORED_BY_PYTHON:
        signal.signal(ignored, signal.SIG_DFL)
    try:
        os.execvp(command[0], command)  # noqa: S606 the command the caller gave, which no shell may read again
    except FileNotFoundError:
        stopped(f"{command[0]} was not found", NOT_FOUND)
    except OSError as error:
        stopped(f"{command[0]} could not be run ({error.strerror})", CANNOT_BE_RUN)


def main() -> NoReturn:
    command = sys.argv[1:]
    if not command or command[0].startswith("-"):
        stopped("name the command to run as the bot, as in: as-bot gh pr list", STOPPED_BEFORE_THE_COMMAND)
    try:
        with contextlib.redirect_stdout(sys.stderr):
            environment = bot_environment(seat_root() / "bot", None)
    except (RefusedError, UnavailableError) as error:
        stopped(f"{command[0]} was not run, because {error}", STOPPED_BEFORE_THE_COMMAND)
    except (OSError, ValueError, KeyError) as error:
        why = f"the bot could not be read or set up ({type(error).__name__}). Run claude-catalog once with --app-env FILE"
        stopped(f"{command[0]} was not run, because {why}", STOPPED_BEFORE_THE_COMMAND)
    act_as_the_bot_from_here_on(environment)
    become(command)


if __name__ == "__main__":
    main()
