#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.15"
# dependencies = [
#     "httpx2==2.18.1",
#     "pydantic==2.14.4",
# ]
# ///
import argparse
import sys
from http import HTTPStatus
from typing import Annotated, Final, Literal

from launchplane import REFUSALS, NoAnswerError, response_to
from pydantic import AfterValidator, BaseModel, Field, TypeAdapter, ValidationError

ONE_PERSON: Final = 0
NEAR_MATCH: Final = 3
SEVERAL: Final = 4
NOBODY: Final = 5
NO_ANSWER: Final = 6
MAY_NOT_LOOK_UP: Final = "this seat's login may not look people up. Tell Chris"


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


def answer_about(who: str) -> Answer:
    response = response_to("POST", "/people", {"who": who})
    if response.status_code != HTTPStatus.OK:
        reason = (REFUSALS | {HTTPStatus.FORBIDDEN: MAY_NOT_LOOK_UP}).get(response.status_code, "it could not do the lookup")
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
