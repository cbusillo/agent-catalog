# ruff: noqa: INP001 (the scripts that use this module load it from its own folder, which is not a package)
import os
import re
from http import HTTPStatus
from ipaddress import ip_address
from pathlib import Path
from typing import Final

import httpx2

SEAT: Final = "AGENT_SEAT"
LOGINS: Final = Path(".config/agent-catalog/launchplane")
OPEN_TO_OTHERS: Final = 0o077
ANSWER_SECONDS: Final = 15
REFUSALS: Final[dict[int, str]] = {
    HTTPStatus.UNAUTHORIZED: "it does not accept this seat's key. Tell Chris",
    HTTPStatus.TOO_MANY_REQUESTS: "it was asked too often. Ask again in a minute",
    HTTPStatus.SERVICE_UNAVAILABLE: "it is being updated and is back soon. Ask again in a minute",
}


class NoAnswerError(Exception):
    pass


class NoLoginError(NoAnswerError):
    pass


def from_home(path: Path) -> Path:
    return path.relative_to(Path.home())


def key_file(seat: Path) -> Path:
    if not seat.is_relative_to(Path.home()):
        message = "this seat's checkout is not in the home folder, and only a seat in there can have a Launchplane login"
        raise NoLoginError(message)
    return Path.home() / LOGINS / f"{from_home(seat)}.key"


def text_of(file: Path, missing: NoAnswerError) -> str:
    try:
        return file.read_text().strip()
    except FileNotFoundError as error:
        raise missing from error
    except (OSError, UnicodeDecodeError) as error:
        message = f"~/{from_home(file)} could not be read ({type(error).__name__})"
        raise NoAnswerError(message) from error


def seat_key() -> str:
    seat = os.environ.get(SEAT)
    if not seat:
        message = f"this session does not say which seat it belongs to ({SEAT} is not set), so it has no Launchplane login"
        raise NoLoginError(message)
    file = key_file(Path(seat))
    message = (
        f"this seat has no Launchplane login yet. Chris decides which seat gets one, so ask him; its key goes in "
        f"~/{from_home(file)}, readable by him alone. Never use another seat's"
    )
    return key_in(file, NoLoginError(message))


def key_in(file: Path, missing: NoAnswerError) -> str:
    shown = f"~/{from_home(file)}"
    key = text_of(file, missing)
    if file.stat().st_mode & OPEN_TO_OTHERS:
        message = f"others on this machine may read the key. Ask Chris to run: chmod 600 {shown}"
        raise NoAnswerError(message)
    if not re.fullmatch(r"[!-~]+", key):
        message = f"{shown} does not hold one key and nothing else"
        raise NoAnswerError(message)
    return key


def is_this_machine(host: str) -> bool:
    try:
        return host == "localhost" or ip_address(host).is_loopback
    except ValueError:
        return False


def keeps_the_key_private(address: str) -> bool:
    try:
        url = httpx2.URL(address)
    except httpx2.InvalidURL:
        return False
    return bool(url.host) and (url.scheme == "https" or (url.scheme == "http" and is_this_machine(url.host)))


def launchplane_address() -> str:
    file = Path.home() / LOGINS / "address"
    missing = f"this machine does not have Launchplane's address yet. It goes in ~/{from_home(file)}"
    address = text_of(file, NoAnswerError(missing))
    if not keeps_the_key_private(address):
        message = (
            f"the address in ~/{from_home(file)} is not one the key may go to. Ask Chris to correct it: it must be a whole "
            "address that starts with https://, so that the key never travels in plain text"
        )
        raise NoAnswerError(message)
    return address


def signed_with(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def response_to(
    method: str, path: str, body: object = None, *, headers: dict[str, str] | None = None, seconds: int | None = None
) -> httpx2.Response:
    sent = dict(headers or {})
    if "Authorization" not in sent:
        sent |= signed_with(seat_key())
    address = launchplane_address()
    within = seconds or ANSWER_SECONDS
    try:
        with httpx2.Client(timeout=within, trust_env=False) as client:
            return client.request(method, f"{address.rstrip('/')}{path}", json=body, headers=sent)
    except httpx2.TimeoutException as error:
        message = f"it did not answer within {within} seconds"
        raise NoAnswerError(message) from error
    except httpx2.HTTPError as error:
        message = f"it could not be reached ({type(error).__name__})"
        raise NoAnswerError(message) from error
