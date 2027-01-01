#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.15"
# dependencies = [
#     "httpx2==2.18.1",
#     "psutil==7.2.2",
# ]
# ///
import re
import sys
from pathlib import Path
from typing import Final

sys.path.insert(0, str(Path(__file__).resolve().parent))

from chat import sign_of_an_agent

IS_HIS: Final = 0
IS_PLAIN: Final = 3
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


if __name__ == "__main__":
    sys.exit(IS_HIS if starts_a_session_in_this_window(sys.argv[1:]) and sign_of_an_agent() is None else IS_PLAIN)
