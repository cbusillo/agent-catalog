import os
from pathlib import Path
from typing import Final, NoReturn

REDACTED: Final = "[the run's token]"
PRIVATE_FILE: Final = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW


class CannotJudgeError(Exception):
    pass


def stop(message: str) -> NoReturn:
    raise SystemExit(message)


def private(path: Path) -> Path:
    descriptor = os.open(path, PRIVATE_FILE, 0o600)
    os.fchmod(descriptor, 0o600)
    os.close(descriptor)
    return path


def write_private(path: Path, text: str) -> None:
    descriptor = os.open(path, PRIVATE_FILE | os.O_TRUNC, 0o600)
    os.fchmod(descriptor, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(text)


def redacted(text: str, secret: str) -> str:
    return text.replace(secret, REDACTED)


def save(path: Path, text: str, secret: str) -> None:
    write_private(path, redacted(text, secret))
