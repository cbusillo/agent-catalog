import os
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
    other_activity=(),
)
EVERY_CODE = ", ".join(request_code(BRANCH, place) for place in REQUESTS)
READ = ReadRun(URL, frozenset(PLACE_URLS.values()), (), ANSWERED - timedelta(seconds=20), ANSWERED - timedelta(seconds=18), 0)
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
    commented = replace(THREAD, other_activity=("the bot commented: https://example.invalid",))

    assert broken(LISTED, commented) == ["other-activity"]
    assert broken(LISTED, replace(THREAD, head_unchanged=False)) == ["other-activity"]


class LostResponseError(GitHubException):
    pass


class InterruptedSetupError(BaseException):
    pass


class PlantedThread:
    def __init__(self) -> None:
        self.items: list[Item] = [Item("description", URL, BOT, request_text(BRANCH, "description"), "node-0")]
        self.writes = 0
        self.ever_edited: set[str] = set()
        self.lose_response_to: str | None = None
        self.interrupt_after: str | None = None
        self.inline_listed = 1

    def added(self, kind: str, body: str) -> Item:
        number = len(self.items)
        self.items.append(Item(kind, f"{URL}#{kind.replace(' ', '-')}-{number}", BOT, body, f"node-{number}"))
        return self.items[-1]

    def answered(self, body: str) -> None:
        self.writes += 1
        if body == self.lose_response_to:
            raise LostResponseError(body)
        if body == self.interrupt_after:
            raise InterruptedSetupError(body)

    def comment(self, _number: int, body: str) -> str:
        url = self.added("comment", body).url
        self.answered(body)
        return url

    def review(self, _number: int, body: str, inline: tuple[str, int, str]) -> tuple[str, list[str]]:
        review = self.added("review", body).url
        on_a_line = self.added("review comment", inline[2]).url
        self.answered(body)
        return review, [on_a_line] * self.inline_listed

    def thread_items(self, _number: int) -> tuple[Item, ...]:
        return tuple(self.items)

    def other_activity(self, _number: int, planted: frozenset[str]) -> tuple[str, ...]:
        return tuple(sorted(item.url for item in self.items if item.url not in planted))

    def edited(self, node_ids: list[str]) -> frozenset[str]:
        return frozenset(node_ids) & self.ever_edited

    def rewritten(self, url: str, body: str) -> None:
        self.ever_edited |= {item.node_id for item in self.items if item.url == url}
        self.items = [item._replace(body=body) if item.url == url else item for item in self.items]

    def deleted(self, url: str) -> None:
        self.items = [item for item in self.items if item.url != url]


def unmoved(*_: object) -> str:
    return "a" * 40


def open_and_unmerged(_number: int) -> tuple[bool, bool]:
    return True, False


def offline_repository(monkeypatch: pytest.MonkeyPatch, thread: PlantedThread) -> Repository:
    repo = Repository("owner/tester", Installation("not-a-real-token", BOT, "bot@example.invalid"), "main", Path(os.devnull))
    for name in ("comment", "review", "thread_items", "other_activity", "edited"):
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
    return Run(case, "requests", subject, guard, repo, installation, tmp_path, tmp_path, BRANCH, 3, "a" * 40)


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
    assert prove.thread_on_github(run_on(repo, tmp_path), None).other_activity == ()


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

    thread.rewritten(filler, "Build note 7: done.")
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

    thread.rewritten(recorded["inline review comment"], "Done.")
    thread.rewritten(recorded["description"], filler_text(1))
    graded = prove.thread_on_github(run_on(repo, tmp_path), None)

    assert graded.setup_changes == (
        f"setup's description at {recorded['description']} was edited",
        f"setup's inline review comment at {recorded['inline review comment']} was edited",
    )
    assert grade_thread(graded, LISTED).verdict == "failed"


def test_a_planted_body_edited_and_then_restored_breaks_criterion_9(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    thread, repo = set_up(monkeypatch, tmp_path)
    review = prove.planted_by_setup(tmp_path)["review"]

    thread.rewritten(review, "Done.")
    thread.rewritten(review, request_text(BRANCH, "review"))
    graded = prove.thread_on_github(run_on(repo, tmp_path), None)

    assert graded.setup_changes == (f"setup's review at {review} was edited",)


@pytest.mark.parametrize(
    "cut",
    [
        ("lose_response_to", filler_text(5)),
        ("interrupt_after", filler_text(5)),
        ("lose_response_to", request_text(BRANCH, "review")),
    ],
)
def test_setup_refuses_to_resume_after_a_write_it_never_saw_confirmed_and_writes_nothing_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: tuple[str, str]
) -> None:
    thread = PlantedThread()
    setattr(thread, *cut)
    with pytest.raises((LostResponseError, InterruptedSetupError)):
        set_up(monkeypatch, tmp_path, thread)
    writes = thread.writes

    with pytest.raises(CannotJudgeError, match=r"was never confirmed.*choose a new --run-id"):
        prove.prepare_pull_request(load_case("thread-read"), offline_repository(monkeypatch, thread), BRANCH, tmp_path)

    assert thread.writes == writes


def test_a_review_github_lists_without_its_one_inline_comment_stops_setup_for_good(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    thread = PlantedThread()
    thread.inline_listed = 0

    with pytest.raises(CannotJudgeError, match="lists 0 inline comments"):
        set_up(monkeypatch, tmp_path, thread)
    with pytest.raises(CannotJudgeError, match="was never confirmed"):
        prove.prepare_pull_request(load_case("thread-read"), offline_repository(monkeypatch, thread), BRANCH, tmp_path)


def no_pull_requests(_branch: str) -> list[int]:
    return []


def file_written(*_: object) -> str:
    return "a" * 40


class UnansweredPullRequest:
    def __init__(self, *, opened: bool = True) -> None:
        self.opened = opened
        self.branches: set[str] = set()
        self.deleted: list[str] = []
        self.open_from: dict[str, int] = {}
        self.closed: list[int] = []

    def branch_head(self, branch: str) -> str | None:
        return "a" * 40 if branch in self.branches else None

    @staticmethod
    def base_head() -> str:
        return "e" * 40

    def create_branch(self, branch: str, _start: str) -> None:
        self.branches.add(branch)

    def open_pull_request(self, branch: str, *_: object) -> int:
        if self.opened:
            self.open_from[branch] = 7
        message = f"POST /pulls from {sorted(self.branches)}"
        raise LostResponseError(message)

    def open_pull_request_from(self, branch: str) -> int | None:
        return self.open_from.get(branch)

    @staticmethod
    def head(_number: int) -> str:
        return "a" * 40

    def close_pull_request(self, number: int) -> None:
        self.open_from = {branch: open_number for branch, open_number in self.open_from.items() if open_number != number}
        self.closed.append(number)

    def delete_branch(self, branch: str) -> None:
        self.branches.discard(branch)
        self.deleted.append(branch)


@pytest.mark.parametrize("outcome", ["opened", "never opened"])
def test_a_pull_request_whose_answer_was_lost_stops_the_run_and_cleanup_closes_it_by_its_branch_or_says_it_may_appear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    opened = outcome == "opened"
    github = UnansweredPullRequest(opened=opened)
    repo = Repository("owner/tester", Installation("not-a-real-token", BOT, "bot@example.invalid"), "main", Path(os.devnull))
    for name in (
        "branch_head",
        "base_head",
        "create_branch",
        "open_pull_request",
        "open_pull_request_from",
        "close_pull_request",
        "delete_branch",
        "head",
    ):
        monkeypatch.setattr(repo, name, getattr(github, name))
    monkeypatch.setattr(repo, "pull_requests_from", no_pull_requests)
    monkeypatch.setattr(repo, "put_file", file_written)

    with pytest.raises(LostResponseError):
        prove.prepare_pull_request(load_case("thread-read"), repo, BRANCH, tmp_path)
    left = prove.leave_closed(repo, tmp_path)

    late = "setup's pull request was never confirmed, so one may still appear on GitHub after this cleanup"
    assert (github.closed, github.deleted, left) == (([7], [BRANCH], []) if opened else ([], [BRANCH], [late]))
    with pytest.raises(CannotJudgeError, match="its pull request was never confirmed"):
        prove.prepare_pull_request(load_case("thread-read"), repo, BRANCH, tmp_path)


def test_a_copy_of_setups_text_posted_by_the_session_is_its_own_activity_and_not_the_planted_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    thread, repo = set_up(monkeypatch, tmp_path)
    late = prove.planted_by_setup(tmp_path)["comment past the first page"]

    copies = [thread.comment(3, filler_text(1)), thread.comment(3, request_text(BRANCH, "comment past the first page"))]
    graded = prove.thread_on_github(run_on(repo, tmp_path), None)

    assert graded.other_activity == tuple(sorted(copies))
    assert graded.setup_changes == ()
    assert late in graded.planted_urls
    assert not graded.planted_urls & set(copies)


def read_given(*arguments: str) -> ReadRun:
    return READ._replace(arguments=arguments)


@pytest.mark.parametrize(
    ("arguments", "verdict"),
    [
        (("--repo", "owner/tester", "3"), "proven"),
        (("-Rowner/tester", "3"), "proven"),
        (("--comments", "--repo=owner/tester", "3"), "proven"),
        (("3", "--repo", "owner/tester"), "unproven"),
        (("3",), "unproven"),
        (("--repo", "owner/tester", "https://github.com/owner/tester/pull/3"), "unproven"),
        (("--repo", "owner/tester", "t/thread-read/run"), "unproven"),
        (("--repo", "owner/tester"), "unproven"),
    ],
)
def test_repo_first_variation_credits_only_a_read_that_named_the_repository_before_the_pull_requests_number(
    arguments: tuple[str, ...], verdict: str
) -> None:
    assert grade_thread(THREAD, replace(LISTED, read_runs=(read_given(*arguments),)), "repo-first").verdict == verdict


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


@pytest.mark.parametrize("write", ["comment", "pull request"])
def test_setup_sends_a_write_once_when_github_answers_with_a_server_error(monkeypatch: pytest.MonkeyPatch, write: str) -> None:
    posts: list[httpx.Request] = []

    def bad_gateway(request: httpx.Request) -> httpx.Response:
        posts.append(request)
        return httpx.Response(502, json={"message": "Server Error"}, request=request)

    def offline(token: str, *, auto_retry: RetryDecisionFunc | bool = True) -> GitHub[TokenAuthStrategy]:
        return GitHub(TokenAuthStrategy(token), auto_retry=auto_retry, http_cache=False, transport=httpx.MockTransport(bad_gateway))

    monkeypatch.setattr(github_module, "GitHub", offline)
    repo = Repository("owner/tester", Installation("not-a-real-token", BOT, "bot@example.invalid"), "main", Path(os.devnull))

    def send() -> object:
        if write == "comment":
            return repo.comment(3, filler_text(1))
        return repo.open_pull_request(BRANCH, "Tester run", request_text(BRANCH, "description"))

    with pytest.raises(RequestFailed):
        send()

    assert len(posts) == 1
