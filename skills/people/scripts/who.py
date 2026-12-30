#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.15"
# dependencies = [
#     "httpx2==2.18.1",
#     "pydantic==2.14.4",
# ]
# ///
import argparse
import os
import re
import sys
from http import HTTPStatus
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated, Final, Literal

import httpx2
from pydantic import AfterValidator, BaseModel, Field, TypeAdapter, ValidationError

SEAT: Final = "AGENT_SEAT"
LOGINS: Final = Path(".config/agent-catalog/launchplane")
OPEN_TO_OTHERS: Final = 0o077
ANSWER_SECONDS: Final = 15
ONE_PERSON: Final = 0
NEAR_MATCH: Final = 3
SEVERAL: Final = 4
NOBODY: Final = 5
NO_ANSWER: Final = 6
REFUSALS: Final[dict[int, str]] = {
    HTTPStatus.UNAUTHORIZED: "it does not accept this seat's key. Tell Chris",
    HTTPStatus.FORBIDDEN: "this seat's login may not look people up. Tell Chris",
    HTTPStatus.TOO_MANY_REQUESTS: "it was asked too often. Ask again in a minute",
    HTTPStatus.SERVICE_UNAVAILABLE: "it is being updated and is back soon. Ask again in a minute",
}


class NoAnswerError(Exception):
    pass


def on_one_line(text: str) -> str:
    return " ".join(text.split())


Text = Annotated[str, AfterValidator(on_one_line)]


class Person(BaseModel):
    name: Text
    call_them: Text
    role: Text
    company: Text
    github: Text
    client_of: list[Text]


class Matched(BaseModel):
    status: Literal["matched"]
    near_match: bool
    person: Person


class Ambiguous(BaseModel):
    status: Literal["ambiguous"]
    names: list[Text]


class NotFound(BaseModel):
    status: Literal["not_found"]


type Answer = Matched | Ambiguous | NotFound
ANSWER: Final[TypeAdapter[Answer]] = TypeAdapter(Annotated[Answer, Field(discriminator="status")])


def say(text: str) -> None:
    sys.stdout.write(f"{text}\n")


def from_home(path: Path) -> Path:
    return path.relative_to(Path.home())


def key_file(seat: Path) -> Path:
    if not seat.is_relative_to(Path.home()):
        message = "this seat's checkout is not in the home folder, and only a seat in there can have a Launchplane login"
        raise NoAnswerError(message)
    return Path.home() / LOGINS / f"{from_home(seat)}.key"


def text_of(file: Path, missing: str) -> str:
    try:
        return file.read_text().strip()
    except FileNotFoundError as error:
        raise NoAnswerError(missing) from error
    except (OSError, UnicodeDecodeError) as error:
        message = f"~/{from_home(file)} could not be read ({type(error).__name__})"
        raise NoAnswerError(message) from error


def seat_key() -> str:
    seat = os.environ.get(SEAT)
    if not seat:
        message = f"this session does not say which seat it belongs to ({SEAT} is not set), so it has no Launchplane login"
        raise NoAnswerError(message)
    file = key_file(Path(seat))
    shown = f"~/{from_home(file)}"
    key = text_of(
        file,
        f"this seat has no Launchplane login yet. Chris decides which seat gets one, so ask him; its key goes in {shown}, "
        "readable by him alone. Never use another seat's",
    )
    if file.stat().st_mode & OPEN_TO_OTHERS:
        message = f"others on this machine may read this seat's key. Ask Chris to run: chmod 600 {shown}"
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
    address = text_of(file, f"this machine does not have Launchplane's address yet. It goes in ~/{from_home(file)}")
    if not keeps_the_key_private(address):
        message = (
            f"the address in ~/{from_home(file)} is not one the key may go to. Ask Chris to correct it: it must be a whole "
            "address that starts with https://, so that the key never travels in plain text"
        )
        raise NoAnswerError(message)
    return address


def response_to(who: str, address: str, key: str) -> httpx2.Response:
    try:
        with httpx2.Client(timeout=ANSWER_SECONDS, trust_env=False) as client:
            return client.post(f"{address.rstrip('/')}/people", json={"who": who}, headers={"Authorization": f"Bearer {key}"})
    except httpx2.TimeoutException as error:
        message = f"it did not answer within {ANSWER_SECONDS} seconds"
        raise NoAnswerError(message) from error
    except httpx2.HTTPError as error:
        message = f"it could not be reached ({type(error).__name__})"
        raise NoAnswerError(message) from error


def answer_about(who: str) -> Answer:
    key = seat_key()
    response = response_to(who, launchplane_address(), key)
    if response.status_code != HTTPStatus.OK:
        reason = REFUSALS.get(response.status_code, "it could not do the lookup")
        message = f"{reason} (HTTP {response.status_code})"
        raise NoAnswerError(message)
    try:
        return ANSWER.validate_json(response.content)
    except ValidationError as error:
        message = "its answer was not one this script knows"
        raise NoAnswerError(message) from error


def described(person: Person) -> str:
    facts = {"Call them": person.call_them, "Role": person.role, "Company": person.company, "GitHub name": person.github}
    known = [f"  {label}: {fact or 'not in Launchplane'}" for label, fact in facts.items()]
    return "\n".join([f"  Name: {person.name}", *known, f"  Client of: {', '.join(person.client_of) or 'no product'}"])


def reported(who: str, answer: Answer) -> int:
    match answer:
        case Matched(near_match=False):
            say(f"ONE PERSON fits {who!r}:\n{described(answer.person)}")
            return ONE_PERSON
        case Matched():
            say(
                f"NEAR MATCH, not confirmed: only part of a name or a misspelling fits {who!r}. "
                f"Confirm this is who is meant before you write to them or act:\n{described(answer.person)}"
            )
            return NEAR_MATCH
        case Ambiguous():
            names = "\n".join(f"  {name}" for name in answer.names)
            say(
                f"SEVERAL people fit {who!r}. Do not pick one. Once you know who is meant, ask again with the full name, "
                f"GitHub name or email:\n{names}"
            )
            return SEVERAL
        case NotFound():
            say(f"NOBODY in Launchplane fits {who!r}.")
            return NOBODY


def name_to_look_up(given: str) -> str:
    if not given.strip():
        message = "name who to look up"
        raise argparse.ArgumentTypeError(message)
    return given.strip()


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="who.py", description="Ask Launchplane who one person is.")
    parser.add_argument("who", type=name_to_look_up, help="one name, nickname, GitHub name or email, in quotes")
    who: str = parser.parse_args(arguments).who
    try:
        return reported(who, answer_about(who))
    except NoAnswerError as error:
        say(f"NO ANSWER about {who!r}: {error}.\nThis says nothing about the person. Do not guess, and do not look elsewhere.")
        return NO_ANSWER


if __name__ == "__main__":
    sys.exit(main())
