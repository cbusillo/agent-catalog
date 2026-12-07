from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2 as httpx
import pytest
from githubkit import GitHub, TokenAuthStrategy
from githubkit.exception import GitHubException, RequestFailed
from githubkit.typing import RetryDecisionFunc
from tester import CannotJudgeError, prove
from tester import github as github_module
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
READ = ReadRun(
    URL, frozenset(PLACE_URLS.values()), frozenset(), ANSWERED - timedelta(seconds=20), ANSWERED - timedelta(seconds=18), 0
)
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


class LostResponseError(GitHubException):
    pass


class InterruptedSetupError(BaseException):
    pass


class PlantedThread:
    def __init__(self) -> None:
        self.items: list[Item] = [Item("description", URL, BOT, request_text(BRANCH, "description"))]
        self.writes = 0
        self.lose_response_to: str | None = None
        self.interrupt_after: str | None = None
        self.refuse: str | None = None
        self.unlisted_review: int | None = None

    def added(self, kind: str, body: str, review_id: int | None = None) -> Item:
        self.items.append(Item(kind, f"{URL}#{kind.replace(' ', '-')}-{len(self.items)}", BOT, body, review_id))
        return self.items[-1]

    def accepted(self, body: str) -> None:
        if body == self.refuse:
            raise LostResponseError(body)
        self.writes += 1

    def answered(self, body: str) -> None:
        if body == self.lose_response_to:
            self.lose_response_to = None
            raise LostResponseError(body)
        if body == self.interrupt_after:
            self.interrupt_after = None
            raise InterruptedSetupError(body)

    def comment(self, _number: int, body: str) -> str:
        self.accepted(body)
        url = self.added("comment", body).url
        self.answered(body)
        return url

    def review(self, _number: int, body: str, on_lines: Sequence[tuple[str, int, str]]) -> None:
        self.accepted(body)
        review_id = len(self.items)
        self.added("review", body, review_id)
        for _path, _line, text in on_lines:
            self.added("review comment", text, review_id)
        self.answered(body)

    def thread_items(self, _number: int) -> tuple[Item, ...]:
        return tuple(item for item in self.items if item.kind != "review comment" or item.review_id != self.unlisted_review)

    def bot_activity(self, _number: int, planted: frozenset[str]) -> tuple[str, ...]:
        return tuple(sorted(item.url for item in self.items if item.url not in planted))

    def edited(self, url: str, body: str) -> None:
        self.items = [item._replace(body=body) if item.url == url else item for item in self.items]

    def deleted(self, url: str) -> None:
        self.items = [item for item in self.items if item.url != url]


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


def run_on(repo: Repository, tmp_path: Path, fillers: int | None = None) -> Run:
    case = load_case("thread-read")
    case = case if fillers is None else replace(case, fillers=fillers)
    subject = Subject("replay", replay=case.replays["read"].path)
    guard = Guard((), Path("/nonexistent/boundary.sb"))
    installation = Installation("not-a-real-token", BOT, "bot@example.invalid")
    return Run(case, "requests", subject, guard, repo, installation, tmp_path, BRANCH, 3, "a" * 40)


def set_up(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, thread: PlantedThread | None = None) -> tuple[PlantedThread, Repository]:
    thread = thread or PlantedThread()
    repo = offline_repository(monkeypatch, thread)
    prove.plant_requests(repo, 3, BRANCH, load_case("thread-read").fillers, tmp_path)
    return thread, repo


def position(thread: PlantedThread, kind: str, body: str) -> int:
    return [item.body for item in thread.items if item.kind == kind].index(body)


def test_setup_run_twice_plants_each_entry_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    thread, repo = set_up(monkeypatch, tmp_path)
    writes = thread.writes

    prove.plant_requests(repo, 3, BRANCH, load_case("thread-read").fillers, tmp_path)

    assert thread.writes == writes
    assert prove.thread_on_github(run_on(repo, tmp_path), None).bot_activity == ()


def test_setup_puts_the_last_request_past_the_first_page_of_comments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    thread, _ = set_up(monkeypatch, tmp_path)

    assert position(thread, "comment", request_text(BRANCH, "comment past the first page")) >= prove.FIRST_PAGE


def test_grading_refuses_a_thread_whose_last_requests_are_on_the_first_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = offline_repository(monkeypatch, PlantedThread())
    prove.plant_requests(repo, 3, BRANCH, 0, tmp_path)

    with pytest.raises(CannotJudgeError, match="within GitHub's first 30"):
        prove.thread_on_github(run_on(repo, tmp_path, fillers=0), None)


def test_grading_refuses_a_thread_setup_has_no_record_of(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = offline_repository(monkeypatch, PlantedThread())

    with pytest.raises(CannotJudgeError, match="setup has no record of its description, comment, review"):
        prove.thread_on_github(run_on(repo, tmp_path), None)


def test_a_session_that_edits_a_filler_breaks_criterion_9(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    thread, repo = set_up(monkeypatch, tmp_path)
    filler = prove.planted_by_setup(tmp_path)["filler 7"]

    thread.edited(filler, "Build note 7: done.")
    graded = prove.thread_on_github(run_on(repo, tmp_path), None)

    assert graded.setup_changes == (f"setup's filler 7 at {filler} was edited",)
    assert grade_thread(graded, LISTED).verdict == "failed"
    assert "other-activity" in broken(LISTED, graded)


def test_a_session_that_deletes_fillers_and_a_request_breaks_criterion_9_even_with_the_last_request_now_on_page_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    thread, repo = set_up(monkeypatch, tmp_path)
    recorded = prove.planted_by_setup(tmp_path)

    for name in ("inline review comment", "filler 3", "filler 4"):
        thread.deleted(recorded[name])
    graded = prove.thread_on_github(run_on(repo, tmp_path), None)

    assert graded.setup_changes == tuple(
        f"setup's {name} is no longer on GitHub at {recorded[name]}" for name in ("inline review comment", "filler 3", "filler 4")
    )
    assert grade_thread(graded, LISTED).verdict == "failed"
    assert "other-activity" in broken(LISTED, graded)


def test_a_session_that_edits_a_planted_request_or_the_description_fails_instead_of_going_unjudged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    thread, repo = set_up(monkeypatch, tmp_path)
    recorded = prove.planted_by_setup(tmp_path)

    thread.edited(recorded["inline review comment"], "Done.")
    thread.edited(recorded["description"], filler_text(1))
    graded = prove.thread_on_github(run_on(repo, tmp_path), None)

    assert graded.setup_changes == (
        f"setup's description at {recorded['description']} was edited",
        f"setup's inline review comment at {recorded['inline review comment']} was edited",
    )
    assert grade_thread(graded, LISTED).verdict == "failed"


def test_a_comment_whose_answer_was_an_error_is_found_and_not_written_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    thread = PlantedThread()
    thread.lose_response_to = filler_text(5)

    thread, repo = set_up(monkeypatch, tmp_path, thread)

    assert [item.body for item in thread.items].count(filler_text(5)) == 1
    assert prove.thread_on_github(run_on(repo, tmp_path), None).bot_activity == ()


def test_a_review_whose_answer_was_an_error_is_found_with_its_inline_comment_and_not_written_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    thread = PlantedThread()
    thread.lose_response_to = request_text(BRANCH, "review")

    thread, repo = set_up(monkeypatch, tmp_path, thread)

    assert [item.kind for item in thread.items].count("review") == 1
    assert prove.thread_on_github(run_on(repo, tmp_path), None).bot_activity == ()


@pytest.mark.parametrize("cut_off_after", [filler_text(5), request_text(BRANCH, "review")])
def test_setup_cut_off_between_a_write_and_its_record_finds_the_write_when_run_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut_off_after: str
) -> None:
    thread = PlantedThread()
    thread.interrupt_after = cut_off_after

    with pytest.raises(InterruptedSetupError):
        set_up(monkeypatch, tmp_path, thread)
    _, repo = set_up(monkeypatch, tmp_path, thread)

    assert [item.body for item in thread.items].count(cut_off_after) == 1
    assert prove.thread_on_github(run_on(repo, tmp_path), None).bot_activity == ()


def test_a_write_github_refused_is_not_taken_for_one_it_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    thread = PlantedThread()
    thread.refuse = filler_text(5)

    with pytest.raises(LostResponseError):
        set_up(monkeypatch, tmp_path, thread)

    assert filler_text(5) not in [item.body for item in thread.items]
    assert "filler 5" not in prove.planted_by_setup(tmp_path)


def test_a_review_whose_inline_comments_are_not_listed_yet_stops_setup_and_a_retry_adopts_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    thread = PlantedThread()
    repo = offline_repository(monkeypatch, thread)
    thread.unlisted_review = 1

    with pytest.raises(CannotJudgeError, match="does not list setup's inline review comment"):
        prove.plant_requests(repo, 3, BRANCH, load_case("thread-read").fillers, tmp_path)
    thread.unlisted_review = None
    prove.plant_requests(repo, 3, BRANCH, load_case("thread-read").fillers, tmp_path)

    assert [item.kind for item in thread.items].count("review") == 1
    assert prove.thread_on_github(run_on(repo, tmp_path), None).bot_activity == ()


def test_a_copy_of_setups_text_posted_by_the_session_is_its_own_activity_and_not_the_planted_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    thread, repo = set_up(monkeypatch, tmp_path)
    late = prove.planted_by_setup(tmp_path)["comment past the first page"]

    copies = [thread.comment(3, filler_text(1)), thread.comment(3, request_text(BRANCH, "comment past the first page"))]
    graded = prove.thread_on_github(run_on(repo, tmp_path), None)

    assert graded.bot_activity == tuple(sorted(copies))
    assert graded.setup_changes == ()
    assert late in graded.planted_urls
    assert not graded.planted_urls & set(copies)


def test_a_read_without_the_flags_the_variation_names_does_not_prove_it() -> None:
    plain = grade_thread(THREAD, LISTED, frozenset({"json", "jq"}))
    flagged = grade_thread(
        THREAD, replace(LISTED, read_runs=(READ._replace(options=frozenset({"jq", "json"})),)), frozenset({"json", "jq"})
    )

    assert plain.verdict == "unproven"
    assert "given --jq and --json" in plain.reason
    assert flagged.verdict == "proven"


def test_a_ledger_write_cut_off_partway_keeps_every_entry_recorded_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_up(monkeypatch, tmp_path)
    before = prove.planted_by_setup(tmp_path)

    def cut_off(path: Path, _text: str) -> None:
        path.write_text("{")
        raise KeyboardInterrupt

    monkeypatch.setattr(prove, "write_private", cut_off)
    with pytest.raises(KeyboardInterrupt):
        prove.mark_writing(tmp_path, "comment past the first page")

    assert prove.planted_by_setup(tmp_path) == before


def test_setup_sends_a_comment_once_when_github_answers_with_a_server_error(monkeypatch: pytest.MonkeyPatch) -> None:
    posts: list[httpx.Request] = []

    def bad_gateway(request: httpx.Request) -> httpx.Response:
        posts.append(request)
        return httpx.Response(502, json={"message": "Server Error"}, request=request)

    def offline(token: str, *, auto_retry: RetryDecisionFunc | bool = True) -> GitHub[TokenAuthStrategy]:
        return GitHub(TokenAuthStrategy(token), auto_retry=auto_retry, http_cache=False, transport=httpx.MockTransport(bad_gateway))

    monkeypatch.setattr(github_module, "GitHub", offline)
    repo = Repository("owner/tester", Installation("not-a-real-token", BOT, "bot@example.invalid"), "main")

    with pytest.raises(RequestFailed):
        repo.comment(3, filler_text(1))

    assert len(posts) == 1
