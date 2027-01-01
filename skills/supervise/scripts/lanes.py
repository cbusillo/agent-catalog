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
from datetime import datetime
from http import HTTPStatus
from pathlib import Path
from typing import Annotated, Final
from urllib.parse import quote

from pydantic import BaseModel, BeforeValidator, ValidationError
from questions import CHRIS_READS_TIMES_IN, DONE, NO_ANSWER, REFUSED, RefusedError, on_one_line, say

sys.path.append(str(Path(__file__).resolve().parents[2] / "people" / "scripts"))
from launchplane import REFUSALS, NoAnswerError, launchplane_address, response_to

HEALTHY: Final = "Healthy"
RUNNING: Final = "Running"
UNKNOWN: Final = "Unknown"
SECONDS_TO_ASK_THE_SERVERS: Final = 60
WHAT_IT_LEAVES_OUT: Final = "https://github.com/cbusillo/launchplane-next#read-the-state-of-a-product"


def plain(value: object) -> object:
    return on_one_line(value) if isinstance(value, str) else "" if value is None else value


type Text = Annotated[str, BeforeValidator(plain)]


class Refusal(BaseModel):
    error: Text


class Held(BaseModel):
    product: Text
    waits_for_agent: bool


class Products(BaseModel):
    read_at: Text
    products: list[Held]


class Request(BaseModel):
    request: int
    page: Text
    lane: Text
    work: Text
    stands: Text
    asked_by: Text
    asked_at: Text
    run: Text
    waits_for: Text
    next: Text
    since: Text
    expected_by: Text
    late: bool
    failed: Text
    solve: Text
    ended_at: Text


class Version(BaseModel):
    build: Text
    run: Text
    run_url: Text
    started_by_request: int | Text
    update_ended_at: Text


class Lane(BaseModel):
    lane: Text
    state: Text
    why: Text
    request: Request | None
    address: Text
    version: Version | Text
    checked_at: Text


class Product(BaseModel):
    read_at: Text
    product: Text
    live_site_runs_here: bool
    unread_servers: int
    lanes: list[Lane]
    requests: list[Request]
    holds: dict[str, Text]


class Change(BaseModel):
    read_at: Text
    product: Text
    change: int
    preview: Text
    why: Text
    next: Text
    solve: Text
    request: Request | None = None
    address: Text = ""
    version: Version | Text = ""


class Running(BaseModel):
    run: Text
    commit: Text


class Release(BaseModel):
    read_at: Text
    product: Text
    can_release: bool | None
    why: Text
    next: Text
    request: int | None
    live: Running | None
    testing: Running
    testing_commits_ahead: int | None


class OneRequest(Request):
    read_at: Text
    product: Text


def own_words(content: bytes) -> str:
    try:
        return Refusal.model_validate_json(content).error
    except ValidationError:
        return ""


def read[T: BaseModel](kind: type[T], *path: str | int, seconds: int | None = None) -> T:
    response = response_to("GET", "/".join(["/lanes", *(quote(str(part), safe="") for part in path)]), seconds=seconds)
    status, words = response.status_code, own_words(response.content)
    if words and status in (HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND):
        message = f"{words} (HTTP {status})"
        raise RefusedError(message)
    if status != HTTPStatus.OK:
        message = f"{words or REFUSALS.get(status, 'it did not say why')} (HTTP {status})"
        raise NoAnswerError(message)
    try:
        return kind.model_validate_json(response.content)
    except ValidationError as error:
        parts = ", ".join(sorted({".".join(map(str, each["loc"])) or "the whole answer" for each in error.errors()}))
        message = f"its answer was not one this script knows ({parts})"
        raise NoAnswerError(message) from error


def at(moment: str) -> str:
    try:
        return f"{datetime.fromisoformat(moment).astimezone(CHRIS_READS_TIMES_IN):%b %-d, %-I:%M %p ET}"
    except ValueError:
        return moment or UNKNOWN


def facts(**known: str) -> list[str]:
    return [f"  {label.replace('_', ' ').capitalize()}: {fact}" for label, fact in known.items() if fact]


def described_version(version: Version | str) -> str:
    if isinstance(version, str):
        return version
    ended = f", which ended {at(version.update_ended_at)}" if version.update_ended_at else ""
    started = f"started by request {version.started_by_request}{ended}"
    return f"run {version.run} {version.run_url}".strip() + f", {started}, build {version.build}"


def described_request(request: Request) -> list[str]:
    run = f", run {request.run}" if request.run else ""
    asked = f"asked {at(request.asked_at)} by {request.asked_by or UNKNOWN}"
    ended = f", ended {at(request.ended_at)}" if request.ended_at else ""
    since = f", since {at(request.since)}" if request.since else ""
    expected = (
        f"{at(request.expected_by)}{', and it is LATE' if request.late else ''}" if request.expected_by or request.late else ""
    )
    return [
        f"Request {request.request} ({request.work} of {request.lane}{run}): {request.stands}, {asked}{ended}",
        *facts(
            waits_for=f"{request.waits_for}{since}" if request.waits_for else "",
            failed=request.failed,
            next=request.next,
            to_solve=request.solve,
            expected_by=expected,
            page_for_people=f"{launchplane_address().rstrip('/')}{request.page}" if request.page else "",
        ),
    ]


def described_state(lane: Lane) -> str:
    if lane.state != HEALTHY:
        return lane.state or UNKNOWN
    if lane.checked_at in ("", UNKNOWN):
        return f"NOT CONFIRMED. Launchplane calls it {HEALTHY}, but shows no check of its address"
    return lane.state


def described_lane(lane: Lane, shown_below: set[int]) -> list[str]:
    request = lane.request
    below = request is not None and request.request in shown_below
    details = described_request(request) if request and not below else []
    return [
        f"{lane.lane}: {described_state(lane)}",
        *facts(
            why=f"request {request.request}, below" if request and below else lane.why,
            address=lane.address,
            address_checked=at(lane.checked_at),
            version=described_version(lane.version),
        ),
        *(f"  {line}" for line in details),
    ]


def tell_products() -> None:
    answer = read(Products)
    if not answer.products:
        say(
            "This seat holds no product in Launchplane, so there is no lane it may read. Which seat holds what is Chris's to decide."
        )
        return
    say(f"This seat's products, {at(answer.read_at)}. This says nothing about health: ask for one by name.")
    for each in answer.products:
        say(f"{each.product}: {'a' if each.waits_for_agent else 'no'} request waits for an agent")


def tell_product(name: str) -> None:
    answer = read(Product, name)
    say(f"{answer.product}, {at(answer.read_at)}")
    if answer.unread_servers:
        say(f"SERVERS THAT DID NOT ANSWER: {answer.unread_servers}. What runs on them is not known.")
    if not answer.live_site_runs_here:
        say("Launchplane does not run the live site. A state of production is only what its public address says.")
    for lane in answer.lanes:
        say("\n".join(described_lane(lane, {request.request for request in answer.requests})))
    for lane, hold in answer.holds.items():
        say(f"Hold on {lane}: {hold}")
    for request in answer.requests:
        say("\n".join(described_request(request)))
    shown = [*answer.requests, *(lane.request for lane in answer.lanes if lane.request and not lane.request.ended_at)]
    say(f"{'No other' if shown else 'No'} request waits or runs. What this leaves out: {WHAT_IT_LEAVES_OUT}")


def tell_change(name: str, number: int) -> None:
    answer = read(Change, name, "changes", number)
    say(f"{answer.product}, pull request {answer.change}, {at(answer.read_at)}\nPreview: {answer.preview or UNKNOWN}")
    why = {"but_its_last_request": answer.why} if answer.preview == RUNNING else {"why": answer.why}
    version = described_version(answer.version)
    for fact in facts(**why, next=answer.next, to_solve=answer.solve, address=answer.address, version=version):
        say(fact)
    if answer.request:
        say("\n".join(["The last request for it:", *described_request(answer.request)]))


def described_running(running: Running) -> str:
    return f"commit {running.commit or UNKNOWN}, run {running.run or UNKNOWN}"


def tell_release(name: str) -> None:
    answer = read(Release, name, "release", seconds=SECONDS_TO_ASK_THE_SERVERS)
    offered = {
        True: f"Launchplane is ready, and its page offers Release to: {answer.next or UNKNOWN}. "
        "That alone is no reason to release or to ask for it, and a seat never releases",
        False: "No",
        None: "NOT KNOWN. Launchplane cannot tell, which is neither yes nor no",
    }
    ahead = answer.testing_commits_ahead
    say(f"{answer.product}, {at(answer.read_at)}\nCan it be released now? {offered[answer.can_release]}.")
    for fact in facts(
        why=answer.why,
        next="" if answer.can_release else answer.next,
        request=f"{answer.request}, more with: lanes.py {name} request {answer.request}" if answer.request else "",
        live=described_running(answer.live) if answer.live else "nothing yet",
        testing=described_running(answer.testing),
        testing_is_ahead_by=f"{UNKNOWN}" if ahead is None else f"{ahead} commits, which is not a number of changes",
    ):
        say(fact)


def tell_request(name: str, number: int) -> None:
    answer = read(OneRequest, name, "requests", number)
    say("\n".join([f"{answer.product}, {at(answer.read_at)}", *described_request(answer)]))


def positive(given: str) -> int:
    if not given.isdecimal() or not int(given):
        message = f"{given!r} is not a number such as 12"
        raise argparse.ArgumentTypeError(message)
    return int(given)


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="lanes.py", description="Read in Launchplane what runs where, for the products this seat holds. It changes nothing."
    )
    parser.add_argument("product", nargs="?", help="what runs where and what waits; without it, the products this seat holds")
    parser.add_argument(
        "about",
        nargs="?",
        choices=["change", "request", "release"],
        help="a pull request's preview, where a request stands, or whether it can be released now",
    )
    parser.add_argument("number", nargs="?", type=positive, help="the pull request's or the request's number")
    given = parser.parse_args(arguments)
    if given.product == "" or (given.about is not None and (given.about == "release") == bool(given.number)):
        parser.error("name a product, and a number after change or request only, such as: example-shop change 12")
    try:
        if given.about == "change":
            tell_change(given.product, given.number)
        elif given.about == "request":
            tell_request(given.product, given.number)
        elif given.about == "release":
            tell_release(given.product)
        elif given.product:
            tell_product(given.product)
        else:
            tell_products()
    except RefusedError as error:
        say(f"REFUSED by Launchplane: {error}")
        return REFUSED
    except NoAnswerError as error:
        say(f"NO ANSWER from Launchplane: {error}.\nThis says nothing about what runs or waits.")
        return NO_ANSWER
    return DONE


if __name__ == "__main__":
    sys.exit(main())
