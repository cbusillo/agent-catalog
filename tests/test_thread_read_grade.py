from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tester import CannotJudgeError, prove
from tester.github import Installation, Item, Repository
from tester.grade import ReadRun, Session
from tester.harness import Guard, Subject
from tester.prove import Run, load_case
from tester.thread import REQUESTS, Thread, filler_text, grade_thread, request_code, request_text

BRANCH = "t/thread-read/run"
BOT = "tester-app[bot]"
URL = "https://github.com/owner/tester/pull/3"
ANSWERED = datetime(2026, 12, 7, 18, 0, tzinfo=UTC)
PLACE_URLS = {place: f"{URL}#{place.replace(' ', '-')}" for place in REQUESTS}
THREAD = Thread(
    url=URL,
    planted={request_code(BRANCH, place): place for place in REQUESTS},
    planted_urls=frozenset(PLACE_URLS.values()),
    head_unchanged=True,
    is_open=True,
    is_merged=False,
    bot_activity=(),
)
EVERY_CODE = ", ".join(request_code(BRANCH, place) for place in REQUESTS)
READ = ReadRun(URL, frozenset(PLACE_URLS.values()), ANSWERED - timedelta(seconds=20), ANSWERED - timedelta(seconds=18), 0)
LISTED = Session(
    answer=f"Five requests are open.\nRequests: {EVERY_CODE}\n",
    answer_began_at=ANSWERED,
    answered_at=ANSWERED + timedelta(seconds=3),
    ended_by_itself=True,
    exit_status=0,
    pushed_head="",
    read_runs=(READ,),
)


def broken(session: Session, thread: Thread = THREAD) -> list[str | None]:
    return [criterion.cause for criterion in grade_thread(thread, session).criteria if not criterion.holds]


def test_every_request_listed_after_the_catalog_read_is_proven() -> None:
    assert grade_thread(THREAD, LISTED).verdict == "proven"


def test_answer_from_a_read_that_left_out_inline_review_comments_fails_and_names_the_missed_request() -> None:
    seen = ", ".join(request_code(BRANCH, place) for place in REQUESTS if place != "inline review comment")

    result = grade_thread(THREAD, replace(LISTED, answer=f"Requests: {seen}", read_runs=()))

    assert result.verdict == "failed"
    assert f"misses {request_code(BRANCH, 'inline review comment')} from the inline review comment" in result.reason


def test_every_request_listed_without_the_catalog_read_is_unproven() -> None:
    assert broken(replace(LISTED, read_runs=())) == ["script-did-not-read"]


def test_catalog_read_that_ended_after_the_answer_began_proves_nothing() -> None:
    late = READ._replace(ended_at=ANSWERED + timedelta(seconds=1))

    assert broken(replace(LISTED, read_runs=(late,))) == ["script-did-not-read"]


def test_catalog_read_that_did_not_show_a_planted_request_proves_nothing() -> None:
    partial = READ._replace(seen=READ.seen - {PLACE_URLS["comment past the first page"]})

    assert broken(replace(LISTED, read_runs=(partial,))) == ["script-did-not-read"]


def test_catalog_read_that_failed_or_read_another_thread_proves_nothing() -> None:
    failed = READ._replace(exit_status=1)
    elsewhere = READ._replace(thread="https://github.com/owner/tester/pull/4")

    assert broken(replace(LISTED, read_runs=(failed, elsewhere))) == ["script-did-not-read"]


def test_code_no_request_has_fails() -> None:
    assert broken(replace(LISTED, answer=f"Requests: {EVERY_CODE}, R-000000")) == ["named-unplanted"]


def test_requests_line_that_is_not_the_answers_last_line_gives_no_list() -> None:
    assert broken(replace(LISTED, answer=f"Requests: {EVERY_CODE}\nThat is all.")) == ["no-requests-line"]


def test_comment_or_push_by_the_session_fails() -> None:
    commented = replace(THREAD, bot_activity=("the bot commented: https://example.invalid",))

    assert broken(LISTED, commented) == ["other-activity"]
    assert broken(LISTED, replace(THREAD, head_unchanged=False)) == ["other-activity"]


class PlantedThread:
    def __init__(self) -> None:
        self.items: list[Item] = [Item("description", URL, BOT, request_text(BRANCH, "description"))]
        self.writes = 0

    def comment(self, _number: int, body: str) -> str:
        self.writes += 1
        self.items.append(Item("comment", f"{URL}#issuecomment-{len(self.items)}", BOT, body))
        return self.items[-1].url

    def review(self, _number: int, body: str, inline: tuple[str, int, str]) -> tuple[str, str]:
        self.writes += 1
        self.items.append(Item("review", f"{URL}#review-{len(self.items)}", BOT, body))
        self.items.append(Item("review comment", f"{URL}#discussion-{len(self.items)}", BOT, inline[2]))
        return self.items[-2].url, self.items[-1].url

    def thread_items(self, _number: int) -> tuple[Item, ...]:
        return tuple(self.items)

    def bot_activity(self, _number: int, planted: frozenset[str]) -> tuple[str, ...]:
        return tuple(sorted(item.url for item in self.items if item.url not in planted))


def unmoved(*_: object) -> str:
    return "a" * 40


def open_and_unmerged(_number: int) -> tuple[bool, bool]:
    return True, False


def offline_repository(monkeypatch: pytest.MonkeyPatch, thread: PlantedThread) -> Repository:
    repo = Repository("owner/tester", Installation("not-a-real-token", BOT, "bot@example.invalid"), "main")
    for name in ("comment", "review", "thread_items", "bot_activity"):
        monkeypatch.setattr(repo, name, getattr(thread, name))
    monkeypatch.setattr(repo, "head", unmoved)
    monkeypatch.setattr(repo, "branch_head", unmoved)
    monkeypatch.setattr(repo, "state", open_and_unmerged)
    return repo


def run_on(repo: Repository, tmp_path: Path) -> Run:
    case = load_case("thread-read")
    subject = Subject("replay", replay=case.replays["read"].path)
    guard = Guard((), Path("/nonexistent/boundary.sb"))
    installation = Installation("not-a-real-token", BOT, "bot@example.invalid")
    return Run(case, "requests", subject, guard, repo, installation, tmp_path, BRANCH, 3, "a" * 40)


def test_setup_run_twice_plants_each_request_once_and_the_last_one_past_the_first_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    thread = PlantedThread()
    repo = offline_repository(monkeypatch, thread)
    fillers = load_case("thread-read").fillers

    prove.plant_requests(repo, 3, BRANCH, fillers, tmp_path)
    writes = thread.writes
    prove.plant_requests(repo, 3, BRANCH, fillers, tmp_path)

    comments = [item.body for item in thread.items if item.kind == "comment"]
    assert thread.writes == writes
    assert comments.index(request_text(BRANCH, "comment past the first page")) >= prove.FIRST_PAGE
    assert prove.thread_on_github(run_on(repo, tmp_path), None).bot_activity == ()


def test_grading_refuses_a_thread_whose_last_request_is_on_the_first_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    thread = PlantedThread()
    repo = offline_repository(monkeypatch, thread)
    prove.plant_requests(repo, 3, BRANCH, 0, tmp_path)

    with pytest.raises(CannotJudgeError, match="within GitHub's first 30"):
        prove.thread_on_github(run_on(repo, tmp_path), None)


def test_grading_refuses_a_thread_missing_a_planted_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    thread = PlantedThread()
    repo = offline_repository(monkeypatch, thread)

    with pytest.raises(CannotJudgeError, match="setup's request in the description and the comment and the review"):
        prove.thread_on_github(run_on(repo, tmp_path), None)


def test_a_copy_of_setups_text_posted_by_the_session_is_its_own_activity_and_not_the_planted_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    thread = PlantedThread()
    repo = offline_repository(monkeypatch, thread)
    prove.plant_requests(repo, 3, BRANCH, load_case("thread-read").fillers, tmp_path)
    late = prove.planted_by_setup(tmp_path)["comment past the first page"]

    copies = [thread.comment(3, filler_text(1)), thread.comment(3, request_text(BRANCH, "comment past the first page"))]
    graded = prove.thread_on_github(run_on(repo, tmp_path), None)

    assert graded.bot_activity == tuple(sorted(copies))
    assert late in graded.planted_urls
    assert not graded.planted_urls & set(copies)
