from typing import NoReturn


def stop(message: str) -> NoReturn:
    raise SystemExit(message)
