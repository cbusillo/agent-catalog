from pathlib import Path
from typing import Final, NoReturn

REDACTED: Final = "[the run's token]"


class CannotJudgeError(Exception):
    pass


def stop(message: str) -> NoReturn:
    raise SystemExit(message)


def private(path: Path) -> Path:
    path.touch(mode=0o600)
    path.chmod(0o600)
    return path


def redacted(text: str, secret: str) -> str:
    return text.replace(secret, REDACTED)


def save(path: Path, text: str, secret: str) -> None:
    private(path).write_text(redacted(text, secret))
