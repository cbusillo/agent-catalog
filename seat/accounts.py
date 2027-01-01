# ruff: noqa: INP001 (start.py and own.py load this from their own folder, which is not a package)
import os
import sys
from pathlib import Path
from typing import Final

sys.path.append(str(Path(__file__).resolve().parent.parent / "skills" / "launch" / "scripts"))

from launch import ACCOUNTS, RefusedError

USUAL_ACCOUNTS: Final = ".config/agent-catalog/accounts.json"


def use_the_usual_account_file_unless_another_is_named() -> str:
    file = os.environ.get(ACCOUNTS) or str(Path.home() / USUAL_ACCOUNTS)
    if not Path(file).exists():
        message = f"there is no account file at {file}. Write it as docs/launch.md shows, or name another with {ACCOUNTS}"
        raise RefusedError(message)
    os.environ[ACCOUNTS] = file
    return file


def account_name(profile: Path) -> str:
    return profile.name.partition("@")[0]
