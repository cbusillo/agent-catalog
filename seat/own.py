#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.15"
# dependencies = [
#     "httpx2==2.18.1",
#     "psutil==7.2.2",
# ]
# ///
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

sys.path.insert(0, str(Path(__file__).resolve().parent))

from accounts import account_name, use_the_usual_account_file_unless_another_is_named
from chat import sign_of_an_agent
from launch import (
    CREDENTIAL_OVERRIDES,
    PROFILE_VARIABLES,
    Account,
    RefusedError,
    UnavailableError,
    account_snapshot,
    chosen_by_use_next,
    receipt_problem,
    say,
    seat_entries,
)

IS_HIS: Final = 0
IS_PLAIN: Final = 3
PICK_SECONDS: Final = 5
SHORT_PRINT_HELP_OR_VERSION: Final = re.compile(r"-[A-Za-z]*[phv]")
NO_SESSION_IN_THIS_WINDOW: Final = frozenset(
    {"--print", "--help", "--version", "--bg", "--background", "--cloud", "--environment", "--desktop", "--tmux"}
)
SUBCOMMANDS: Final = frozenset(
    {
        "accept-program",
        "agents",
        "attach",
        "auth",
        "auto-mode",
        "doctor",
        "gateway",
        "import",
        "install",
        "kill",
        "logs",
        "mcp",
        "plugin",
        "plugins",
        "purge",
        "respawn",
        "rm",
        "setup-token",
        "stop",
        "ultrareview",
        "update",
        "upgrade",
    }
)


def starts_a_session_in_this_window(words: list[str]) -> bool:
    return not any(
        word in SUBCOMMANDS or word.partition("=")[0] in NO_SESSION_IN_THIS_WINDOW or SHORT_PRINT_HELP_OR_VERSION.fullmatch(word)
        for word in words
    )


def picked_account() -> Account:
    use_the_usual_account_file_unless_another_is_named()
    return chosen_by_use_next(account_snapshot(PICK_SECONDS), seat_entries(), "claude")


def tell_context_panel_while_the_session_starts(pick: Account) -> None:
    if os.fork():
        return
    os.setsid()
    nowhere = os.open(os.devnull, os.O_RDWR)
    for stream in (0, 1, 2):
        os.dup2(nowhere, stream)
    receipt_problem(pick, datetime.now(UTC))


# catalog.zsh shows the first line and gives the others to env, one word each.
def say_the_account_and_what_env_needs_for_it() -> None:
    if os.environ.get(PROFILE_VARIABLES["claude"]):
        say("")
        return
    try:
        pick = picked_account()
    except (RefusedError, UnavailableError) as error:
        say(" ".join(f"This session starts on your default account: {error}".split()))
        return
    profile = str(pick.profile)
    say(" ".join(f"Account: {account_name(Path(profile))}. Context Panel's Use next picked it: {pick.why}".split()))
    for credential in CREDENTIAL_OVERRIDES["claude"]:
        say(f"-u\n{credential}")
    say(f"{PROFILE_VARIABLES['claude']}={profile}")
    tell_context_panel_while_the_session_starts(pick)


def main() -> int:
    if not starts_a_session_in_this_window(sys.argv[1:]) or sign_of_an_agent() is not None:
        return IS_PLAIN
    say_the_account_and_what_env_needs_for_it()
    return IS_HIS


if __name__ == "__main__":
    sys.exit(main())
