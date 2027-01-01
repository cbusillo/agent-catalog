import json
from typing import Any, Final

import httpx2
import lanes
import pytest

READ_AT: Final = "2027-01-01T18:00:00+00:00"
CHECKED: Final = "2027-01-01T17:59:00+00:00"
NOT_HELD: Final = "This seat doesn't hold that product."
VERSION: Final[dict[str, Any]] = {
    "build": "sha256:1",
    "run": "7",
    "run_url": "https://github.com/example/bikes/actions/runs/7",
    "started_by_request": 40,
    "update_ended_at": "2026-12-31T20:00:00+00:00",
}
WORKING: Final[dict[str, Any]] = {
    "request": 41,
    "page": "/odoo/requests/41",
    "lane": "testing",
    "work": "move",
    "stands": "working",
    "asked_by": "bikes seat",
    "asked_at": "2027-01-01T17:00:00+00:00",
    "run": "8",
    "waits_for": "Waiting for request 39.",
    "next": "Launchplane",
    "since": "2027-01-01T17:05:00+00:00",
    "expected_by": "2027-01-01T17:30:00+00:00",
    "late": True,
    "failed": "",
    "solve": "",
    "ended_at": None,
}
FAILED: Final = WORKING | {
    "request": 42,
    "page": "/odoo/requests/42",
    "lane": "preview-12",
    "stands": "failed",
    "waits_for": "",
    "next": "An agent",
    "since": None,
    "expected_by": None,
    "late": False,
    "failed": "The version didn't pass its checks.",
    "solve": "Run the version's own checks, then push a fix.",
    "ended_at": "2027-01-01T17:10:00+00:00",
}
TESTING: Final[dict[str, Any]] = {
    "lane": "testing",
    "state": "Healthy",
    "why": "",
    "request": None,
    "address": "https://testing.bikes.example",
    "version": VERSION,
    "checked_at": CHECKED,
    "read_at": CHECKED,
}
PRODUCT: Final[dict[str, Any]] = {
    "read_at": READ_AT,
    "product": "bikes",
    "live_site_runs_here": True,
    "unread_servers": 0,
    "lanes": [TESTING],
    "requests": [],
    "holds": {},
}
NO_PREVIEW: Final[dict[str, Any]] = {
    "read_at": READ_AT,
    "product": "bikes",
    "change": 12,
    "preview": "Not seen running",
    "why": FAILED["failed"],
    "next": "An agent",
    "solve": FAILED["solve"],
    "request": FAILED,
}

RELEASE: Final[dict[str, Any]] = {
    "read_at": READ_AT,
    "product": "bikes",
    "can_release": True,
    "why": "",
    "next": "Director",
    "request": None,
    "live": {"run": "7", "commit": "aaa111"},
    "testing": {"run": "9", "commit": "bbb222"},
    "testing_commits_ahead": 4,
}


class Desk:
    def __init__(self, said: pytest.CaptureFixture[str]) -> None:
        self.said = said
        self.answer = httpx2.Response(200)
        self.asked: list[tuple[str, str]] = []

    def response_to(self, method: str, path: str, **_: object) -> httpx2.Response:
        self.asked.append((method, path))
        return self.answer

    def told(self, answer: object, *arguments: str, status: int = 200) -> tuple[int, str]:
        self.answer = httpx2.Response(status, content=answer if isinstance(answer, str) else json.dumps(answer))
        code = lanes.main(list(arguments))
        return code, self.said.readouterr().out


@pytest.fixture
def desk(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Desk:
    made = Desk(capsys)
    monkeypatch.setattr(lanes, "response_to", made.response_to)
    monkeypatch.setattr(lanes, "launchplane_address", lambda: "https://launchplane.example/")
    return made


def test_every_question_is_only_a_read_of_its_own_address(desk: Desk) -> None:
    desk.told({"read_at": READ_AT, "products": []})
    desk.told(PRODUCT, "bikes")
    desk.told(NO_PREVIEW, "bikes", "change", "12")
    desk.told({"read_at": READ_AT, "product": "bikes"} | WORKING, "bikes", "request", "41")
    desk.told(RELEASE, "bikes", "release")
    desk.told(PRODUCT, "bikes/changes/12?x")

    paths = [
        "/lanes",
        "/lanes/bikes",
        "/lanes/bikes/changes/12",
        "/lanes/bikes/requests/41",
        "/lanes/bikes/release",
        "/lanes/bikes%2Fchanges%2F12%3Fx",
    ]
    assert desk.asked == [("GET", path) for path in paths]


def test_a_seat_without_a_product_is_told_so_and_not_shown_an_empty_list(desk: Desk) -> None:
    code, said = desk.told({"read_at": READ_AT, "products": []})

    assert code == lanes.DONE
    assert said.startswith("This seat holds no product")


def test_the_list_of_products_says_who_waits_and_is_not_taken_for_health(desk: Desk) -> None:
    held = [{"product": "bikes", "waits_for_agent": True}, {"product": "boats", "waits_for_agent": False}]

    _, said = desk.told({"read_at": READ_AT, "products": held})

    assert "nothing about health" in said
    assert "bikes: a request waits for an agent\nboats: no request waits for an agent\n" in said


def test_a_healthy_lane_shows_what_runs_there_and_when_it_was_checked(desk: Desk) -> None:
    code, said = desk.told(PRODUCT, "bikes")

    assert code == lanes.DONE
    assert "testing: Healthy\n" in said
    assert "Address checked: Jan 1, 12:59 PM ET\n" in said
    assert f"run 7 {VERSION['run_url']}, started by request 40" in said


@pytest.mark.parametrize(
    "lane", [{"state": "Unknown", "why": "No public check"}, {"state": ""}, {"checked_at": "Unknown"}, {"checked_at": None}]
)
def test_what_launchplane_could_not_check_is_never_shown_as_healthy(desk: Desk, lane: dict[str, Any]) -> None:
    _, said = desk.told(PRODUCT | {"lanes": [TESTING | {"version": "Unknown"} | lane]}, "bikes")

    assert "testing: Healthy" not in said
    assert "testing: Unknown\n" in said or "testing: NOT CONFIRMED." in said
    assert lane.get("why", "") in said


def test_servers_that_did_not_answer_and_a_live_site_run_elsewhere_are_said_before_any_lane(desk: Desk) -> None:
    _, said = desk.told(PRODUCT | {"unread_servers": 2, "live_site_runs_here": False}, "bikes")

    before = said.partition("testing:")[0]
    assert "DID NOT ANSWER: 2." in before
    assert "does not run the live site" in before


def test_a_request_that_waits_says_for_what_and_whose_move_it_is_and_stands_there_once(desk: Desk) -> None:
    busy = TESTING | {"state": "Deploying", "request": WORKING}

    _, said = desk.told(PRODUCT | {"lanes": [busy], "requests": [WORKING], "holds": {"testing": "On hold"}}, "bikes")

    assert "Why: request 41, below\n" in said
    assert said.count("Waits for: Waiting for request 39., since Jan 1, 12:05 PM ET") == 1
    assert "Next: Launchplane\n" in said
    assert "and it is LATE" in said
    assert "Hold on testing: On hold\n" in said


def test_a_lanes_failed_request_is_told_though_it_no_longer_waits_or_runs(desk: Desk) -> None:
    _, said = desk.told(PRODUCT | {"lanes": [TESTING | {"state": "Stuck", "request": FAILED}]}, "bikes")

    assert f"Failed: {FAILED['failed']}" in said


def test_a_request_shown_only_on_its_lane_is_not_denied_at_the_end(desk: Desk) -> None:
    _, said = desk.told(PRODUCT | {"lanes": [TESTING | {"state": "Updating", "request": WORKING}]}, "bikes")

    assert "No other request waits or runs." in said


def test_an_update_with_no_known_end_is_not_said_to_have_ended(desk: Desk) -> None:
    _, said = desk.told(PRODUCT | {"lanes": [TESTING | {"version": VERSION | {"update_ended_at": None}}]}, "bikes")

    assert "ended" not in said


def test_a_missing_preview_says_why_who_is_next_and_what_helps_in_launchplanes_words(desk: Desk) -> None:
    code, said = desk.told(NO_PREVIEW, "bikes", "change", "12")

    assert code == lanes.DONE
    assert f"Preview: Not seen running\n  Why: {FAILED['failed']}\n  Next: An agent\n  To solve: {FAILED['solve']}\n" in said
    assert "Request 42 (move of preview-12, run 8): failed" in said


def test_a_product_that_has_no_previews_says_so_though_its_answer_names_no_request(desk: Desk) -> None:
    bot = NO_PREVIEW | {"preview": "No previews", "why": "A bot has no previews.", "next": "", "solve": "Nothing."}
    del bot["request"]

    assert "Preview: No previews\n  Why: A bot has no previews.\n" in desk.told(bot, "bikes", "change", "12")[1]


def test_a_running_preview_whose_newer_version_failed_does_not_give_that_as_the_reason_it_runs(desk: Desk) -> None:
    behind = NO_PREVIEW | {"preview": "Running", "address": "pr-12.bikes.example", "version": VERSION}

    _, said = desk.told(behind, "bikes", "change", "12")

    assert f"But its last request: {FAILED['failed']}" in said
    assert "Address: pr-12.bikes.example\n" in said
    assert "Version: run 7" in said


def test_a_request_links_to_the_page_a_person_can_open(desk: Desk) -> None:
    _, said = desk.told({"read_at": READ_AT, "product": "bikes"} | FAILED, "bikes", "request", "42")

    assert "https://launchplane.example/odoo/requests/42\n" in said


@pytest.mark.parametrize(
    ("status", "words", "code"),
    [
        (403, NOT_HELD, lanes.REFUSED),
        (404, "This product has no request with that number.", lanes.REFUSED),
        (401, "Use a current Seat key.", lanes.NO_ANSWER),
        (503, "Unknown. This product's description could not be read.", lanes.NO_ANSWER),
    ],
)
def test_a_refusal_is_told_in_launchplanes_own_words(desk: Desk, status: int, words: str, code: int) -> None:
    given, said = desk.told({"error": words}, "bikes", status=status)

    assert given == code
    assert words in said


def test_the_page_shown_during_an_update_is_no_answer_and_is_not_printed(desk: Desk) -> None:
    code, said = desk.told("<!doctype html><h1>Back soon</h1>", "bikes", status=503)

    assert code == lanes.NO_ANSWER
    assert lanes.REFUSALS[503] in said
    assert "<" not in said


def test_a_field_launchplane_adds_later_stops_nothing(desk: Desk) -> None:
    newer = PRODUCT | {"new": 1, "lanes": [TESTING | {"new": 1}]}

    assert desk.told(newer, "bikes")[0] == lanes.DONE


def test_a_warning_launchplane_no_longer_sends_is_named_and_not_taken_for_all_is_well(desk: Desk) -> None:
    older = {name: value for name, value in PRODUCT.items() if name != "unread_servers"}

    code, said = desk.told(older, "bikes")

    assert code == lanes.NO_ANSWER
    assert "unread_servers" in said
    assert "Healthy" not in said


def test_a_release_that_is_offered_names_both_versions_and_never_invites_the_seat_to_release(desk: Desk) -> None:
    _, said = desk.told(RELEASE, "bikes", "release")

    assert "Can it be released now? Launchplane is ready, and its page offers Release to: Director." in said
    assert "no reason to release or to ask for it" in said
    assert "Next:" not in said
    assert "A seat never releases" in said
    assert "Live: commit aaa111, run 7" in said
    assert "Testing: commit bbb222, run 9" in said
    assert "4 commits, which is not a number of changes" in said


def test_a_release_launchplane_cannot_judge_is_told_as_neither_yes_nor_no(desk: Desk) -> None:
    unknown = {"can_release": None, "why": "GitHub did not answer.", "testing_commits_ahead": None, "live": None}
    _, said = desk.told(RELEASE | unknown, "bikes", "release")

    assert "Can it be released now? NOT KNOWN." in said
    assert "Why: GitHub did not answer." in said
    assert "Testing is ahead by: Unknown" in said
    assert "Live: nothing yet" in said


def test_a_release_that_is_held_up_says_why_who_acts_and_where_to_read_more(desk: Desk) -> None:
    held = {"can_release": False, "why": "A request is running.", "next": "Launchplane", "request": 41}
    _, said = desk.told(RELEASE | held, "bikes", "release")

    assert "Can it be released now? No.\n  Why: A request is running.\n  Next: Launchplane\n" in said
    assert "lanes.py bikes request 41" in said


@pytest.mark.parametrize(
    "arguments", [["bikes", "change"], ["bikes", "request", "0"], ["bikes", "promote", "12"], ["bikes", "release", "12"], [""]]
)
def test_an_incomplete_question_asks_launchplane_nothing(desk: Desk, arguments: list[str]) -> None:
    with pytest.raises(SystemExit):
        lanes.main(arguments)

    assert desk.asked == []
