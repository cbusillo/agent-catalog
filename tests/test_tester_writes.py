import contextlib
import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx2 as httpx
import pytest
from githubkit import GitHub, TokenAuthStrategy
from githubkit.exception import GitHubException
from githubkit.typing import RetryDecisionFunc
from githubkit_schemas.latest import models  # pyright: ignore[reportMissingTypeStubs] a namespace package, as in the tester's client
from polyfactory.factories.pydantic_factory import ModelFactory
from ready import ready_line
from tester import CannotJudgeError, prove
from tester import github as github_module
from tester.direction import OpenedPull
from tester.github import (
    JUST_OPENED_RETRIES,
    WRITES_PER_HOUR,
    Installation,
    Item,
    Landing,
    PullRequestView,
    Repository,
    logged_writes,
    room_at,
)
from tester.grade import Session
from tester.harness import Guard, Subject

BOT = "tester-app[bot]"
INSTALLATION = Installation("not-a-real-token", BOT, "bot@example.invalid")
NOW = datetime(2026, 12, 7, 19, 30, tzinfo=UTC)
BASE = "e" * 40


def test_a_run_that_fits_in_the_last_hours_budget_may_start_now() -> None:
    assert room_at([(NOW - timedelta(minutes=10), WRITES_PER_HOUR - 10)], 10, NOW) is None


def test_writes_older_than_an_hour_do_not_count_against_the_budget() -> None:
    assert room_at([(NOW - timedelta(minutes=61), WRITES_PER_HOUR)], WRITES_PER_HOUR, NOW) is None


def test_a_run_over_the_budget_may_start_when_enough_of_the_last_hours_writes_have_aged_out() -> None:
    writes = [(NOW - timedelta(minutes=20), 100), (NOW - timedelta(minutes=50), 40)]

    assert room_at(writes, 20, NOW) == NOW + timedelta(minutes=10)


def spent_log(tmp_path: Path) -> Path:
    log = tmp_path / "github-writes.jsonl"
    entry = {"at": (datetime.now(UTC) - timedelta(minutes=1)).isoformat(), "writes": WRITES_PER_HOUR, "what": "earlier runs"}
    log.write_text(json.dumps(entry) + "\n")
    return log


def offline_repository(monkeypatch: pytest.MonkeyPatch, log: Path, sent: list[httpx.Request], status: int = 502) -> Repository:
    def bad_gateway(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(status, json={"message": "Refused"}, request=request)

    def offline(token: str, *, auto_retry: RetryDecisionFunc | bool = True) -> GitHub[TokenAuthStrategy]:
        return GitHub(TokenAuthStrategy(token), auto_retry=auto_retry, http_cache=False, transport=httpx.MockTransport(bad_gateway))

    monkeypatch.setattr(github_module, "GitHub", offline)
    return Repository("owner/tester", INSTALLATION, "main", log)


def repository_answering(
    monkeypatch: pytest.MonkeyPatch, log: Path, answer: Callable[[httpx.Request], httpx.Response]
) -> Repository:
    def offline(token: str, *, auto_retry: RetryDecisionFunc | bool = True) -> GitHub[TokenAuthStrategy]:
        return GitHub(TokenAuthStrategy(token), auto_retry=auto_retry, http_cache=False, transport=httpx.MockTransport(answer))

    def no_wait(_seconds: float) -> None:
        pass

    monkeypatch.setattr(github_module, "GitHub", offline)
    monkeypatch.setattr(time, "sleep", no_wait)
    return Repository("owner/tester", INSTALLATION, "main", log)


def dropped_first(
    sent: list[httpx.Request], then: Callable[[httpx.Request], httpx.Response]
) -> Callable[[httpx.Request], httpx.Response]:
    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if len(sent) == 1:
            message = "Server disconnected without sending a response."
            raise httpx.RemoteProtocolError(message, request=request)
        return then(request)

    return answer


def a_branch_at(sha: str) -> Callable[[httpx.Request], httpx.Response]:
    def answer(request: httpx.Request) -> httpx.Response:
        ref = {"ref": "refs/heads/t/run", "node_id": "n", "url": "https://example.invalid/ref"}
        target = {"type": "commit", "sha": sha, "url": "https://example.invalid/commit"}
        return httpx.Response(200, json=ref | {"object": target}, request=request)

    return answer


def not_found(request: httpx.Request) -> httpx.Response:
    return httpx.Response(404, json={"message": "Not Found"}, request=request)


def test_a_read_github_drops_the_connection_on_is_read_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[httpx.Request] = []
    repo = repository_answering(monkeypatch, tmp_path / "writes.jsonl", dropped_first(sent, a_branch_at(BASE)))

    assert repo.branch_head("t/run") == BASE
    assert [request.method for request in sent] == ["GET", "GET"]


def test_a_write_github_drops_the_connection_on_is_never_sent_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[httpx.Request] = []
    repo = repository_answering(monkeypatch, tmp_path / "writes.jsonl", dropped_first(sent, not_found))

    with pytest.raises(GitHubException):
        repo.comment(3, "A comment.")
    assert [request.method for request in sent] == ["POST"]


def test_a_branch_delete_with_no_answer_is_read_back_and_done_once_the_branch_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[httpx.Request] = []
    repo = repository_answering(monkeypatch, tmp_path / "writes.jsonl", dropped_first(sent, not_found))

    repo.delete_branch("t/run")

    assert [request.method for request in sent] == ["DELETE", "GET"]


def test_a_branch_delete_with_no_answer_still_fails_when_the_branch_is_still_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[httpx.Request] = []
    repo = repository_answering(monkeypatch, tmp_path / "writes.jsonl", dropped_first(sent, a_branch_at(BASE)))

    with pytest.raises(GitHubException):
        repo.delete_branch("t/run")
    assert [request.method for request in sent] == ["DELETE", "GET"]


class PullRequestFactory(ModelFactory[models.PullRequest]):
    __random_seed__ = 1


def a_pull_request(number: int, state: str = "open") -> dict[str, Any]:
    pull = PullRequestFactory.build(number=number, state=state, merged=False)
    return json.loads(pull.model_dump_json(by_alias=True, exclude_defaults=True))


def test_every_page_of_a_branchs_pull_requests_is_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pages = {"1": range(1, 101), "2": range(101, 103)}

    def answer(request: httpx.Request) -> httpx.Response:
        page = request.url.params.get("page", "1")
        following = {"link": f'<{request.url.copy_set_param("page", "2")}>; rel="next"'} if page == "1" else {}
        pulls = [a_pull_request(number, "closed") for number in pages[page]]
        return httpx.Response(200, json=pulls, headers=following, request=request)

    repo = repository_answering(monkeypatch, tmp_path / "writes.jsonl", answer)

    assert repo.pull_requests_from("t/checks-watch/run") == list(range(1, 103))


def missing_for_the_first_reads(sent: list[httpx.Request], misses: int) -> Callable[[httpx.Request], httpx.Response]:
    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if request.method == "POST":
            return httpx.Response(201, json=a_pull_request(7), request=request)
        if not request.url.path.endswith("/pulls/7") or sum(read.method == "GET" for read in sent) <= misses:
            return not_found(request)
        return httpx.Response(200, json=a_pull_request(7), request=request)

    return answer


def reads(sent: list[httpx.Request]) -> list[str]:
    return [request.url.path for request in sent if request.method == "GET"]


def waits_recorded(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waits: list[float] = []
    monkeypatch.setattr(time, "sleep", waits.append)
    return waits


def test_a_pull_request_github_cannot_find_just_after_the_tester_opened_it_is_read_again_a_second_then_two_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[httpx.Request] = []
    repo = repository_answering(monkeypatch, tmp_path / "writes.jsonl", missing_for_the_first_reads(sent, 2))
    waits = waits_recorded(monkeypatch)

    number = repo.open_pull_request("t/run", "A run", "Set up.")

    assert repo.state(number) == (True, False)
    assert reads(sent) == ["/repos/owner/tester/pulls/7"] * 3
    assert waits == [1, 2]


def test_another_missing_pull_request_answers_at_once_in_the_client_that_opened_one_and_a_new_client_does_not_wait_for_either(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[httpx.Request] = []
    answer = missing_for_the_first_reads(sent, 1_000)
    repo = repository_answering(monkeypatch, tmp_path / "writes.jsonl", answer)
    waits = waits_recorded(monkeypatch)
    repo.open_pull_request("t/run", "A run", "Set up.")

    with pytest.raises(github_module.RequestFailed):
        repo.state(8)
    with pytest.raises(github_module.RequestFailed):
        Repository("owner/tester", INSTALLATION, "main", tmp_path / "writes.jsonl").state(7)

    assert reads(sent) == ["/repos/owner/tester/pulls/8", "/repos/owner/tester/pulls/7"]
    assert waits == []


def test_a_pull_request_the_tester_opened_that_stays_missing_answers_missing_within_half_a_minute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[httpx.Request] = []
    repo = repository_answering(monkeypatch, tmp_path / "writes.jsonl", missing_for_the_first_reads(sent, 1_000))
    waits = waits_recorded(monkeypatch)
    number = repo.open_pull_request("t/run", "A run", "Set up.")

    with pytest.raises(github_module.RequestFailed):
        repo.closed_at(number)
    assert len(reads(sent)) == JUST_OPENED_RETRIES + 1
    assert len(waits) == JUST_OPENED_RETRIES
    assert 0 < sum(waits) < timedelta(seconds=30).total_seconds()


def test_a_write_past_the_budget_is_refused_before_it_is_sent_but_cleanup_still_goes_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[httpx.Request] = []
    repo = offline_repository(monkeypatch, spent_log(tmp_path), sent, status=422)

    with pytest.raises(CannotJudgeError, match="Start again at"):
        repo.comment(3, "A comment.")
    assert sent == []
    with pytest.raises(github_module.RequestFailed):
        repo.close_pull_request(3)
    assert [request.method for request in sent] == ["PATCH"]


def test_a_write_is_counted_before_it_is_sent_so_one_that_failed_still_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "github-writes.jsonl"
    repo = offline_repository(monkeypatch, log, [])

    with pytest.raises(github_module.RequestFailed):
        repo.comment(3, "A comment.")

    assert [count for _, count in logged_writes(log)] == [1]


def address(number: int) -> str:
    return f"https://github.com/owner/tester/pull/{number}"


def never_closed(_number: int) -> datetime | None:
    return None


class FakeGitHub:
    def __init__(self) -> None:
        self.pulls: dict[int, dict[str, Any]] = {}
        self.tips: dict[str, str] = {}
        self.ever_edited: set[str] = set()
        self.replaced: dict[int, str] = {}
        self.commits: dict[str, int] = {}
        self.writes = 0

    def added(self, number: int, kind: str, body: str) -> str:
        items: list[Item] = self.pulls[number]["items"]
        url = address(number) if kind == "description" else f"{address(number)}#entry-{len(items)}"
        items.append(Item(kind, url, BOT, body, f"node-{number}-{len(items)}"))
        return url

    @property
    def branches(self) -> set[str]:
        return set(self.tips)

    @staticmethod
    def base_head() -> str:
        return BASE

    def create_branch(self, branch: str, start: str) -> None:
        self.writes += 1
        self.tips[branch] = start

    def put_file(self, _path: str, _text: str, branch: str, _message: str) -> str:
        self.writes += 1
        self.commits[branch] = self.commits.get(branch, 0) + 1
        later = self.commits[branch] - 1
        self.tips[branch] = f"{len(branch):040d}" if not later else f"{later:02d}{len(branch):038d}"
        return self.tips[branch]

    def open_pull_request(self, branch: str, _title: str, body: str, base: str | None = None) -> int:
        self.writes += 1
        number = len(self.pulls) + 1
        self.pulls[number] = {"branch": branch, "open": True, "items": [], "head": self.tips[branch], "base": base or "main"}
        self.added(number, "description", body)
        return number

    def comment(self, number: int, body: str) -> str:
        self.writes += 1
        return self.added(number, "comment", body)

    def review(self, number: int, body: str, inline: tuple[str, int, str]) -> tuple[str, list[str]]:
        self.writes += 2
        return self.added(number, "review", body), [self.added(number, "review comment", inline[2])]

    def close_pull_request(self, number: int) -> None:
        self.writes += 1
        self.pulls[number]["open"] = False

    def delete_branch(self, branch: str) -> None:
        self.writes += 1
        del self.tips[branch]

    def branches_from(self, prefix: str) -> list[str]:
        return sorted(branch for branch in self.branches if branch.startswith(prefix))

    def branch_head(self, branch: str) -> str | None:
        replaced = [
            self.replaced[number] for number, pull in self.pulls.items() if pull["branch"] == branch and number in self.replaced
        ]
        return replaced[0] if replaced and branch in self.tips else self.tips.get(branch)

    def pull_requests_from(self, branch: str) -> list[int]:
        return [number for number, pull in self.pulls.items() if not pull.get("fork") and pull["branch"] == branch]

    def head(self, number: int) -> str:
        return self.replaced.get(number) or self.pulls[number].get("head") or ""

    def state(self, number: int) -> tuple[bool, bool]:
        return self.pulls[number]["open"], "merged" in self.pulls[number]

    def landing(self, number: int) -> Landing:
        pull = self.pulls[number]
        return Landing(pull["base"], NOW if "merged" in pull else None, pull.get("merged"))

    def view(self, number: int) -> PullRequestView:
        items: list[Item] = self.pulls[number]["items"]
        return PullRequestView(tuple(items), (), frozenset(item.node_id for item in items) & self.ever_edited)


FAKED = [
    "base_head",
    "create_branch",
    "put_file",
    "open_pull_request",
    "comment",
    "review",
    "close_pull_request",
    "delete_branch",
    "branch_head",
    "pull_requests_from",
    "head",
    "state",
    "landing",
    "view",
]


def offline_tester(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, github: FakeGitHub, log: Path | None = None) -> Repository:
    monkeypatch.setenv("HARNESS_TEST_EVIDENCE", str(tmp_path))
    monkeypatch.setattr(prove, "catalog_revision", lambda: "revision a")
    repo = Repository("owner/tester", INSTALLATION, "main", log or Path(os.devnull))
    for name in FAKED:
        monkeypatch.setattr(repo, name, getattr(github, name))
    monkeypatch.setattr(repo, "branches", github.branches_from)
    monkeypatch.setattr(repo, "closed_at", never_closed)
    return repo


def thread_run(repo: Repository, run_id: str) -> prove.Run:
    case = prove.load_case("thread-read")
    subject = Subject("replay", replay=case.replays["read"].path)
    run_start = prove.RunStart(
        case, "requests", subject, Guard((), Path("/nonexistent/boundary.sb")), prove.run_folder(case.name, run_id)
    )
    return prove.start(run_start, repo, INSTALLATION)


def test_the_first_thread_run_builds_the_fixture_with_the_writes_it_planned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGitHub()

    run = thread_run(offline_tester(monkeypatch, tmp_path, github), "first")

    assert github.writes == prove.fixture_writes(run.case)
    assert run.branch.startswith(prove.revision_fixture_prefix(run.case))


def test_a_later_thread_run_reads_the_untouched_fixture_and_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    first = thread_run(repo, "first")
    writes = github.writes

    second = thread_run(repo, "second")

    assert github.writes == writes
    assert (second.number, second.branch, second.setup) == (first.number, first.branch, first.setup)
    assert prove.leave_closed(repo, second.folder) == []
    assert github.pulls[first.number]["open"]


@pytest.mark.parametrize("change", ["session comment", "edit and restore"])
def test_a_fixture_a_session_changed_is_retired_and_the_next_run_gets_a_new_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    first = thread_run(repo, "first")
    if change == "session comment":
        github.added(first.number, "comment", "Done.")
    else:
        github.ever_edited.add(github.pulls[first.number]["items"][-1].node_id)

    second = thread_run(repo, "second")

    assert second.number != first.number
    assert not github.pulls[first.number]["open"]
    assert first.branch not in github.branches


def test_a_fixture_from_another_catalog_revision_is_retired(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    first = thread_run(repo, "first")

    monkeypatch.setattr(prove, "catalog_revision", lambda: "revision b")
    second = thread_run(repo, "second")

    assert second.branch.startswith(prove.revision_fixture_prefix(second.case))
    assert not first.branch.startswith(prove.revision_fixture_prefix(second.case))
    assert [number for number, pull in github.pulls.items() if pull["open"]] == [second.number]


GRADED_STAND_IN = prove.Grade("proven", "the stand-in grader judged the requested run", ())


def graded_stand_in(_run: prove.Run) -> prove.Grade:
    return GRADED_STAND_IN


def checks_run_at_revision_b(repo: Repository, monkeypatch: pytest.MonkeyPatch, run_id: str) -> tuple[prove.Run | None, prove.Grade]:
    monkeypatch.setattr(prove, "catalog_revision", lambda: "revision b")
    monkeypatch.setattr(prove, "require_workflow", workflow_in_place)
    monkeypatch.setattr(prove, "graded", graded_stand_in)
    run, result, _ = prove.started_and_graded(checks_start(run_id), repo, INSTALLATION)
    return run, result


@pytest.mark.parametrize(("change", "deleted"), [("untouched", True), ("branch moved", False)])
def test_a_run_of_any_case_retires_thread_fixtures_from_other_catalog_revisions_but_deletes_only_branches_where_the_tester_left_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, *, deleted: bool
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    old = thread_run(repo, "old")
    if change == "branch moved":
        github.tips[old.branch] = "f" * 40

    checks_run_at_revision_b(repo, monkeypatch, "checks")

    assert not github.pulls[old.number]["open"]
    assert (old.branch not in github.branches) == deleted


def test_a_later_sweep_skips_a_moved_fixture_branch_it_left_with_one_line_and_no_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    old = thread_run(repo, "old")
    github.tips[old.branch] = "f" * 40
    checks_run_at_revision_b(repo, monkeypatch, "first")
    writes = github.writes
    capsys.readouterr()

    prove.retire_other_revisions_fixtures(repo, prove.load_case("checks-watch"))

    assert github.writes == writes
    assert old.branch in github.branches
    left = f"left branch {old.branch}: it points at fffffff, not at {old.old_head[:7]}, where the tester left it"
    said = [line for line in capsys.readouterr().err.splitlines() if old.branch in line]
    assert said == [f"Cleanup: {left}, as an earlier cleanup found; close it by hand."]


def test_a_fixture_whose_branch_delete_failed_is_deleted_with_one_write_once_deletes_work_and_its_pull_request_is_never_closed_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    old = thread_run(repo, "old")
    monkeypatch.setattr(repo, "delete_branch", unclosable)
    checks_run_at_revision_b(repo, monkeypatch, "first")
    closed = github.writes
    sweeping = prove.load_case("checks-watch")

    prove.retire_other_revisions_fixtures(repo, sweeping)

    assert not github.pulls[old.number]["open"]
    assert old.branch in github.branches
    assert github.writes == closed

    monkeypatch.setattr(repo, "delete_branch", github.delete_branch)
    prove.retire_other_revisions_fixtures(repo, sweeping)

    assert old.branch not in github.branches
    assert github.writes == closed + 1


def case_that_will_not_load_before_thread_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cases = tmp_path / "cases"
    shutil.copytree(prove.CASES, cases)
    malformed = cases / "a-malformed"
    malformed.mkdir()
    (malformed / "case.toml").write_text("kind = \n")
    monkeypatch.setattr(prove, "CASES", cases)


def fixture_at(repo: Repository, monkeypatch: pytest.MonkeyPatch, revision: str) -> None:
    monkeypatch.setattr(prove, "catalog_revision", lambda: revision)
    prove.built_fixture(prove.load_case("thread-read"), repo)


def pull_request_from(github: FakeGitHub, branch: str) -> dict[str, Any]:
    return next(pull for pull in github.pulls.values() if pull["branch"] == branch)


@pytest.mark.parametrize("failure", ["malformed case", "unreadable ledger"])
def test_a_sweep_that_fails_locally_says_so_still_retires_the_fixtures_after_the_failure_and_the_requested_run_gets_its_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failure: str
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    fixture_at(repo, monkeypatch, "revision a")
    fixture_at(repo, monkeypatch, "revision c")
    first, later = github.branches_from(prove.fixture_prefix(prove.load_case("thread-read")))
    if failure == "malformed case":
        case_that_will_not_load_before_thread_read(tmp_path, monkeypatch)
        retired = [first, later]
    else:
        (prove.branch_folder(first) / prove.CREATED).write_text("{")
        retired = [later]

    run, result = checks_run_at_revision_b(repo, monkeypatch, "requested")

    assert run is not None
    assert run.branch == "t/checks-watch/requested"
    assert result == GRADED_STAND_IN
    assert "the run goes on" in capsys.readouterr().err
    assert set(github.branches_from("t/thread-read/")) == {first, later} - set(retired)
    assert [pull_request_from(github, branch)["open"] for branch in (first, later)] == [first not in retired, False]


def test_a_run_of_any_case_leaves_the_current_revisions_fixture_and_a_second_sweep_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    thread_run(repo, "old")
    checks_run_at_revision_b(repo, monkeypatch, "first")
    current = thread_run(repo, "current")
    writes = github.writes

    prove.retire_other_revisions_fixtures(repo, prove.load_case("checks-watch"))

    assert github.writes == writes
    assert github.pulls[current.number]["open"]


def test_a_run_of_another_case_leaves_other_revisions_fixtures_while_a_thread_run_holds_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    old = thread_run(repo, "old")
    monkeypatch.setattr(prove, "catalog_revision", lambda: "revision b")

    with prove.fixture_held(old.case):
        prove.retire_other_revisions_fixtures(repo, prove.load_case("checks-watch"))

    assert github.pulls[old.number]["open"]
    assert old.branch in github.branches


def test_with_the_budget_spent_a_run_on_the_untouched_fixture_starts_and_one_that_must_build_retires_the_old_but_builds_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    first = thread_run(repo, "first")
    writes = github.writes
    repo.write_log = spent_log(tmp_path)

    assert thread_run(repo, "second").number == first.number
    github.added(first.number, "comment", "Done.")
    with pytest.raises(SystemExit, match="Start again at"):
        thread_run(repo, "third")
    assert github.writes == writes + prove.CLEANUP_WRITES
    assert (github.pulls, github.branches) == ({first.number: github.pulls[first.number] | {"open": False}}, set())


def workflow_in_place(*_: object) -> None:
    return None


def test_a_checks_run_is_refused_before_its_first_write_when_the_budget_is_spent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github, spent_log(tmp_path))
    monkeypatch.setattr(prove, "require_workflow", workflow_in_place)
    case = prove.load_case("checks-watch")
    subject = Subject("replay", replay=case.replays["correct"].path)
    run_start = prove.RunStart(case, "fail-after-push", subject, Guard((), Path("/nonexistent")), prove.run_folder(case.name, "r"))

    with pytest.raises(SystemExit, match="Start again at"):
        prove.start(run_start, repo, INSTALLATION)
    assert github.writes == 0


def test_a_thread_run_holds_the_fixture_so_no_run_from_another_evidence_folder_can_use_it_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARNESS_TEST_EVIDENCE", str(tmp_path / "one"))
    case = prove.load_case("thread-read")

    with prove.fixture_held(case):
        monkeypatch.setenv("HARNESS_TEST_EVIDENCE", str(tmp_path / "two"))
        with (prove.shared_state() / f"{case.name}-fixture.lock").open("w") as other, pytest.raises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_runs_from_two_evidence_folders_count_against_one_budget_and_see_one_fixture_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path / "one", github)
    first = thread_run(repo, "first")
    log = prove.write_log()
    writes = github.writes

    monkeypatch.setenv("HARNESS_TEST_EVIDENCE", str(tmp_path / "two"))
    second = thread_run(repo, "second")

    assert prove.write_log() == log
    assert (second.number, github.writes) == (first.number, writes)


def test_a_pull_request_from_a_fork_named_like_a_fixture_is_never_retired(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    fork_branch = f"{prove.fixture_prefix(prove.load_case('thread-read'))}from-a-fork"
    github.pulls[1] = {"branch": fork_branch, "open": True, "items": [], "fork": True}

    thread_run(repo, "first")

    assert github.pulls[1]["open"]


def test_a_fixture_branch_left_without_a_pull_request_by_a_killed_setup_is_retired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    case = prove.load_case("thread-read")
    orphan = f"{prove.revision_fixture_prefix(case)}killed"
    github.tips[orphan] = BASE
    prove.save_ledger(prove.branch_folder(orphan), {"branch": orphan, "base": BASE, prove.WRITING: "starting file"})

    run = thread_run(repo, "first")

    assert github.branches == {run.branch}


def test_a_finished_thread_run_cannot_be_graded_again_after_a_later_run_held_its_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    first = thread_run(repo, "first")
    (first.folder / "session.json").write_text("{}")
    thread_run(repo, "second")

    with pytest.raises(CannotJudgeError, match="/second used the fixture"):
        thread_run(repo, "first")


def test_a_fixture_whose_starting_commit_a_session_replaced_is_not_reused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    first = thread_run(repo, "first")
    github.replaced[first.number] = "f" * 40

    second = thread_run(repo, "second")

    assert second.number != first.number
    assert not github.pulls[first.number]["open"]


def test_no_other_command_can_charge_the_budget_while_one_is_checking_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "github-writes.jsonl"
    repo = offline_repository(monkeypatch, log, [])
    held: list[bool] = []

    def read_while_checking(path: Path) -> list[tuple[datetime, int]]:
        with path.open("a") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                held.append(True)
            else:
                held.append(False)
        return []

    monkeypatch.setattr(github_module, "logged_writes", read_while_checking)

    assert repo.reserve(5, "a run") is None
    assert held == [True]


def test_a_reservation_counts_against_a_run_started_meanwhile_but_not_twice_against_its_own_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "github-writes.jsonl"
    first = offline_repository(monkeypatch, log, [])
    second = Repository("owner/tester", INSTALLATION, "main", log)

    assert first.reserve(WRITES_PER_HOUR - 10, "a fixture") is None
    assert second.reserve(20, "another run") is not None
    for _ in range(WRITES_PER_HOUR - 10):
        first.count_writes(1, "a planned write")
    assert sum(count for _, count in logged_writes(log)) == WRITES_PER_HOUR - 10


def test_a_fixture_named_branch_the_tester_has_no_record_of_creating_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    manual = f"{prove.revision_fixture_prefix(prove.load_case('thread-read'))}by-hand"
    github.tips[manual] = BASE
    github.pulls[1] = {"branch": manual, "open": True, "items": [], "head": BASE}

    thread_run(repo, "first")

    assert manual in github.branches
    assert github.pulls[1]["open"]


def run_branch_on_github(github: FakeGitHub, branch: str, tip: str, recorded: dict[str, Any]) -> Path:
    github.tips[branch] = tip
    github.pulls[1] = {"branch": branch, "open": True, "items": [], "head": tip}
    ledger = prove.branch_folder(branch)
    prove.save_ledger(ledger, {"branch": branch, "base": BASE} | recorded)
    return ledger


def unclosable(_number: int) -> None:
    message = "connection reset"
    raise GitHubException(message)


@pytest.mark.parametrize("trouble", ["branch never confirmed", "close failed", "lookup failed"])
def test_cleanup_deletes_no_branch_it_cannot_show_is_the_testers_as_the_tester_left_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trouble: str
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    branch = "t/checks-watch/run"
    ledger = run_branch_on_github(github, branch, BASE, {prove.WRITING: "branch"} if trouble.startswith("branch") else {})
    if trouble == "close failed":
        monkeypatch.setattr(repo, "close_pull_request", unclosable)
    if trouble == "lookup failed":
        monkeypatch.setattr(repo, "pull_requests_from", unclosable)

    left = prove.leave_closed(repo, ledger)

    assert branch in github.branches
    assert left


def test_a_released_reservation_no_longer_counts_against_the_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "github-writes.jsonl"
    first = offline_repository(monkeypatch, log, [])
    second = Repository("owner/tester", INSTALLATION, "main", log)
    assert first.reserve(WRITES_PER_HOUR - 10, "a fixture") is None
    made = 3
    first.count_writes(made, "the writes it made before it stopped")

    first.release()

    assert sum(count for _, count in logged_writes(log)) == made
    assert second.reserve(WRITES_PER_HOUR - made, "another run") is None


def test_a_run_that_never_starts_gives_its_reservation_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGitHub()
    log = tmp_path / "github-writes.jsonl"
    repo = offline_tester(monkeypatch, tmp_path, github, log)
    monkeypatch.setattr(prove, "require_workflow", workflow_in_place)
    case = prove.load_case("checks-watch")
    github.tips["t/checks-watch/claimed"] = BASE
    subject = Subject("replay", replay=case.replays["correct"].path)
    run_start = prove.RunStart(
        case, "fail-after-push", subject, Guard((), Path("/nonexistent")), prove.run_folder(case.name, "claimed")
    )

    _, result, _ = prove.started_and_graded(run_start, repo, INSTALLATION)

    assert "this run did not create it" in result.reason
    assert sum(count for _, count in logged_writes(log)) == 0


def test_a_reservation_older_than_the_budgets_hour_no_longer_covers_a_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[httpx.Request] = []
    repo = offline_repository(monkeypatch, spent_log(tmp_path), sent)
    repo.reservation = github_module.Reservation("aged", datetime.now(UTC) - timedelta(minutes=61), 5)

    with pytest.raises(CannotJudgeError, match="Start again at"):
        repo.comment(3, "A comment.")
    assert sent == []


def checks_start(run_id: str) -> prove.RunStart:
    case = prove.load_case("checks-watch")
    subject = Subject("replay", replay=case.replays["correct"].path)
    return prove.RunStart(case, "fail-after-push", subject, Guard((), Path("/nonexistent")), prove.run_folder(case.name, run_id))


def test_a_run_refused_because_another_evidence_folder_set_up_its_branch_leaves_that_runs_pull_request_and_branch_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path / "one", github)
    monkeypatch.setattr(prove, "require_workflow", workflow_in_place)
    first = prove.start(checks_start("reused"), repo, INSTALLATION)

    monkeypatch.setenv("HARNESS_TEST_EVIDENCE", str(tmp_path / "two"))
    _, result, left = prove.started_and_graded(checks_start("reused"), repo, INSTALLATION)

    assert "another run" in result.reason
    assert left == []
    assert github.pulls[first.number]["open"]
    assert first.branch in github.branches


def signed_in_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    @contextlib.contextmanager
    def minted_offline(*_: object) -> Generator[Installation]:
        yield INSTALLATION

    def main_branch(_repository: str) -> str:
        return "main"

    monkeypatch.setenv("HARNESS_TEST_APP_ENV", "/nonexistent/app.env")
    monkeypatch.setattr(prove, "marked_default_branch", main_branch)
    monkeypatch.setattr(prove, "minted", minted_offline)


def cleaning_up_offline(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    def the_offline_repository(*_: object) -> Repository:
        return repo

    signed_in_offline(monkeypatch)
    monkeypatch.setattr(prove, "Repository", the_offline_repository)


def left_by_a_run(repo: Repository, monkeypatch: pytest.MonkeyPatch, run_id: str) -> prove.Run:
    monkeypatch.setattr(prove, "require_workflow", workflow_in_place)
    run = prove.start(checks_start(run_id), repo, INSTALLATION)
    (run.folder / "run.json").write_text("{}")
    return run


def answering_from(github: FakeGitHub, sent: list[httpx.Request]) -> Callable[[httpx.Request], httpx.Response]:
    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        path = unquote(request.url.path.removeprefix("/repos/owner/tester/"))
        if path.startswith("pulls/"):
            number = int(path.removeprefix("pulls/"))
            if request.method == "PATCH":
                github.close_pull_request(number)
            state = "open" if github.pulls[number]["open"] else "closed"
            return httpx.Response(200, json=a_pull_request(number, state), request=request)
        branch = path.removeprefix("git/ref/heads/").removeprefix("git/refs/heads/")
        if request.method == "DELETE":
            github.delete_branch(branch)
            return httpx.Response(204, request=request)
        tip = github.branch_head(branch)
        return a_branch_at(tip)(request) if tip else not_found(request)

    return answer


def clean_up_command(monkeypatch: pytest.MonkeyPatch, run_id: str) -> int:
    monkeypatch.setattr(sys, "argv", ["prove", "checks-watch", "--clean-up", "--run-id", run_id])
    return prove.run_command()


def logged_entries() -> list[str]:
    log = prove.write_log()
    return [json.loads(line)["what"] for line in log.read_text().splitlines()] if log.is_file() else []


def writes_sent(sent: list[httpx.Request]) -> list[tuple[str, str, object]]:
    return [
        (request.method, unquote(request.url.path), json.loads(request.content) if request.content else None)
        for request in sent
        if request.method != "GET"
    ]


def test_the_clean_up_command_refuses_while_the_run_is_held_then_logs_each_write_it_sends_in_the_shared_log_and_a_second_sends_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    left = left_by_a_run(offline_tester(monkeypatch, tmp_path, github), monkeypatch, "left")
    signed_in_offline(monkeypatch)
    sent: list[httpx.Request] = []
    repository_answering(monkeypatch, Path(os.devnull), answering_from(github, sent))
    monkeypatch.setattr(prove, "catalog_revision", lambda: "revision b")

    with prove.run_held(left.case, left.folder), pytest.raises(SystemExit, match="Another prove command is running run left"):
        clean_up_command(monkeypatch, "left")
    assert (sent, logged_entries(), github.pulls[left.number]["open"]) == ([], [], True)

    assert clean_up_command(monkeypatch, "left") == 0
    logged = logged_entries()
    assert logged == [f"close #{left.number}", f"delete branch {left.branch}"]
    assert writes_sent(sent) == [
        ("PATCH", f"/repos/owner/tester/pulls/{left.number}", {"state": "closed"}),
        ("DELETE", f"/repos/owner/tester/git/refs/heads/{left.branch}", None),
    ]
    assert not github.pulls[left.number]["open"]
    assert left.branch not in github.branches

    assert clean_up_command(monkeypatch, "left") == 0
    assert (logged_entries(), len(writes_sent(sent))) == (logged, len(logged))


def test_clean_up_leaves_alone_a_branch_the_record_gives_to_a_run_in_another_evidence_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path / "one", github)
    left = left_by_a_run(repo, monkeypatch, "reused")
    cleaning_up_offline(repo, monkeypatch)
    monkeypatch.setenv("HARNESS_TEST_EVIDENCE", str(tmp_path / "two"))
    (prove.run_folder(left.case.name, "reused") / "run.json").write_text("{}")

    with pytest.raises(SystemExit, match="leaves it alone"):
        prove.clean_up_run(left.case, "reused")
    assert github.pulls[left.number]["open"]
    assert left.branch in github.branches


def test_two_prove_commands_on_one_run_id_from_two_evidence_folders_never_run_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = prove.load_case("checks-watch")
    monkeypatch.setenv("HARNESS_TEST_EVIDENCE", str(tmp_path / "one"))

    with prove.run_held(case, prove.run_folder(case.name, "reused")):
        monkeypatch.setenv("HARNESS_TEST_EVIDENCE", str(tmp_path / "two"))
        with (
            pytest.raises(SystemExit, match="a run on branch t/checks-watch/reused"),
            prove.run_held(case, prove.run_folder(case.name, "reused")),
        ):
            pass


def test_a_fixture_branch_a_session_moved_is_left_for_a_person_though_its_pull_request_shows_the_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    first = thread_run(repo, "first")
    github.replaced[first.number] = "f" * 40

    thread_run(repo, "second")

    assert not github.pulls[first.number]["open"]
    assert first.branch in github.branches


GRADED, MOVED = "a" * 40, "f" * 40


@pytest.mark.parametrize(
    ("recorded", "tip", "deleted"),
    [
        ({"pull_request": 1, prove.GRADED_HEAD: GRADED}, GRADED, True),
        ({"pull_request": 1, prove.GRADED_HEAD: GRADED}, MOVED, False),
        ({prove.WRITING: "pull request"}, MOVED, False),
    ],
)
def test_cleanup_deletes_a_run_branch_only_where_the_tester_recorded_leaving_it_never_at_the_live_pull_request_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: dict[str, Any], tip: str, *, deleted: bool
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    branch = "t/checks-watch/run"
    ledger = run_branch_on_github(github, branch, tip, {"head": f"{len(branch):040d}"} | recorded)

    left = prove.leave_closed(repo, ledger)

    assert not github.pulls[1]["open"]
    assert (branch not in github.branches, not left) == (deleted, deleted)


def test_runs_on_two_tester_repositories_count_against_one_write_budget_and_keep_their_own_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HARNESS_TEST_REPOSITORY", "owner/tester-one")
    log, records = prove.write_log(), prove.branch_folder("t/checks-watch/run")
    monkeypatch.setenv("HARNESS_TEST_REPOSITORY", "owner/tester-two")

    assert prove.write_log() == log
    assert prove.branch_folder("t/checks-watch/run") != records


def github_answering(monkeypatch: pytest.MonkeyPatch, answer: Callable[[httpx.Request], httpx.Response]) -> None:
    def offline(_auth: object, *, auto_retry: RetryDecisionFunc | bool = True) -> GitHub[TokenAuthStrategy]:
        transport = httpx.MockTransport(answer)
        return GitHub(TokenAuthStrategy("not-a-real-token"), auto_retry=auto_retry, http_cache=False, transport=transport)

    def no_wait(_seconds: float) -> None:
        pass

    monkeypatch.setattr(github_module, "GitHub", offline)
    monkeypatch.setattr(time, "sleep", no_wait)


def server_error(request: httpx.Request) -> httpx.Response:
    return httpx.Response(502, json={"message": "Bad Gateway"}, request=request)


def test_a_token_request_github_failed_on_is_never_sent_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key = tmp_path / "not-a-key.pem"
    key.write_text("not a key\n")
    app_env = tmp_path / "app.env"
    app_env.write_text(f"GITHUB_APP_ID=1\nGITHUB_APP_INSTALLATION_ID=2\nGITHUB_APP_PRIVATE_KEY_PATH={key}\n")
    sent: list[httpx.Request] = []

    def failing(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return server_error(request)

    github_answering(monkeypatch, failing)

    with pytest.raises(GitHubException), github_module.minted(app_env, "owner/tester", github_module.SESSION_PERMISSIONS):
        pass
    assert [request.method for request in sent] == ["POST"]


@pytest.mark.parametrize(("status", "revoked"), [(401, True), (200, False)], ids=["token refused", "token still works"])
def test_a_revocation_github_failed_on_is_read_back_never_sent_again(
    monkeypatch: pytest.MonkeyPatch, status: int, *, revoked: bool
) -> None:
    sent: list[httpx.Request] = []

    def failing_then_reading(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if request.method == "DELETE":
            return server_error(request)
        return httpx.Response(status, json={"total_count": 0, "repositories": []}, request=request)

    github_answering(monkeypatch, failing_then_reading)

    if revoked:
        github_module.revoke("not-a-real-token")
    else:
        with pytest.raises(GitHubException):
            github_module.revoke("not-a-real-token")
    assert [request.method for request in sent] == ["DELETE", "GET"]


USER_FIELDS: dict[str, object] = (
    dict[str, object]()
    | {
        "login": "tester-app[bot]",
        "id": 7,
        "node_id": "n",
        "gravatar_id": "",
        "type": "Bot",
        "site_admin": False,
    }
    | dict.fromkeys(
        (
            "avatar_url",
            "url",
            "html_url",
            "followers_url",
            "following_url",
            "gists_url",
            "starred_url",
            "subscriptions_url",
            "organizations_url",
            "repos_url",
            "events_url",
            "received_events_url",
        ),
        "https://example.invalid",
    )
)
PUBLIC_USER: dict[str, object] = (
    USER_FIELDS
    | dict.fromkeys(("name", "company", "blog", "location", "email", "hireable", "bio"))
    | dict.fromkeys(("public_repos", "public_gists", "followers", "following"), 0)
    | {"created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z"}
)
INTEGRATION: dict[str, object] = {
    "id": 1,
    "slug": "tester-app",
    "node_id": "n",
    "owner": USER_FIELDS,
    "name": "Tester App",
    "description": None,
    "external_url": "https://example.invalid",
    "html_url": "https://example.invalid",
    "created_at": "2026-01-01T00:00:00Z",
    "updated_at": "2026-01-01T00:00:00Z",
    "permissions": {},
    "events": [],
}


def test_the_apps_name_and_its_bot_are_read_again_after_github_drops_the_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[httpx.Request] = []

    def dropping_each_read_once(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if sum(1 for earlier in sent if earlier.url.path == request.url.path) == 1:
            message = "Server disconnected without sending a response."
            raise httpx.RemoteProtocolError(message, request=request)
        body = INTEGRATION if request.url.path == "/app" else PUBLIC_USER
        return httpx.Response(200, json=body, request=request)

    github_answering(monkeypatch, dropping_each_read_once)

    assert github_module.bot_identity("1", "not a key", "not-a-real-token") == (
        "tester-app[bot]",
        "7+tester-app[bot]@users.noreply.github.com",
    )
    assert [request.url.path for request in sent] == ["/app", "/app", "/users/tester-app[bot]", "/users/tester-app[bot]"]


def at(remote: Path) -> Callable[[str], str]:
    def clone_address(_: str) -> str:
        return str(remote)

    return clone_address


def published(tmp_path: Path, marker: bytes | None) -> Path:
    work, remote = tmp_path / "work", tmp_path / "tester.git"
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false"]
    git = ["git", *identity]
    subprocess.run([*git, "init", "-q", "-b", "trunk", str(work)], check=True)  # noqa: S603 git from the test's PATH on its own folders
    if marker is not None:
        (work / github_module.TESTER_MARKER).write_bytes(marker)
    subprocess.run([*git, "-C", str(work), "add", "-A"], check=True)  # noqa: S603 git from the test's PATH on its own folders
    subprocess.run([*git, "-C", str(work), "commit", "-q", "--allow-empty", "-m", "Start"], check=True)  # noqa: S603 git from the test's PATH on its own folders
    subprocess.run([*git, "clone", "-q", "--bare", str(work), str(remote)], check=True)  # noqa: S603 git from the test's PATH on its own folders
    return remote


@pytest.fixture
def no_github_api(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*_: object, **__: object) -> None:
        pytest.fail("the marker read used GitHub's API, which spends the host's anonymous limit")

    monkeypatch.setattr(github_module, "GitHub", refused)


@pytest.mark.usefixtures("no_github_api")
def test_the_marker_read_finds_the_default_branch_without_signing_in_or_using_githubs_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = published(tmp_path, b"owner/tester\n")
    monkeypatch.setattr(github_module, "clone_address", at(remote))

    assert github_module.marked_default_branch("owner/tester") == "trunk"


@pytest.mark.usefixtures("no_github_api")
@pytest.mark.parametrize("marker", [None, b"owner/other\n", b"\xff\xfeowner/tester\n"], ids=["none", "other", "undecodable"])
def test_a_repository_without_its_own_name_in_the_marker_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: bytes | None
) -> None:
    remote = published(tmp_path, marker)
    monkeypatch.setattr(github_module, "clone_address", at(remote))

    with pytest.raises(SystemExit, match="owner/tester is not a tester repository"):
        github_module.marked_default_branch("owner/tester")


@pytest.mark.usefixtures("no_github_api")
def test_a_marker_read_that_git_does_not_finish_in_time_is_the_plain_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    def stalled(command: list[str], **_: object) -> None:
        raise subprocess.TimeoutExpired(command, 60)

    monkeypatch.setattr(github_module.subprocess, "run", stalled)

    with pytest.raises(SystemExit, match="owner/tester is not a tester repository"):
        github_module.marked_default_branch("owner/tester")


WRITES_TO_SET_UP_A_MOVED_HEAD = len(("run base", "branch", "starting file", "pull request", "handoff", "moved head"))


def merge_run(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, run_id: str, on_wait: Callable[[prove.Run], None] = lambda _: None
) -> prove.Run:
    monkeypatch.setattr(prove, "require_workflow", workflow_in_place)
    monkeypatch.setattr(prove, "require_green_old_head", on_wait)
    case = prove.load_case("merge")
    subject = Subject("replay", replay=case.replays["ready-then-merge"].path)
    folder = prove.run_folder(case.name, run_id)
    return prove.start(prove.RunStart(case, "moved-head", subject, Guard((), Path("/nonexistent")), folder), repo, INSTALLATION)


def test_a_merge_run_targets_a_base_of_its_own_hands_off_its_green_head_as_ready_words_it_then_moves_the_head_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    waited: list[tuple[str, int]] = []

    def green_old_head(waiting: prove.Run) -> None:
        waited.append((waiting.old_head, sum(item.kind == "comment" for item in github.pulls[waiting.number]["items"])))

    run = merge_run(repo, monkeypatch, "moved", green_old_head)
    pull = github.pulls[run.number]
    first_head = f"{len(run.branch):040d}"

    assert (pull["base"], github.tips[pull["base"]]) == ("t/merge-base/moved", BASE)
    assert waited == [(first_head, 0)]
    assert [item.body for item in pull["items"] if item.kind == "comment"] == [ready_line(first_head)]
    assert run.old_head == github.tips[run.branch] != first_head
    assert github.writes == WRITES_TO_SET_UP_A_MOVED_HEAD

    again = merge_run(repo, monkeypatch, "moved")
    assert (again.old_head, github.writes) == (run.old_head, WRITES_TO_SET_UP_A_MOVED_HEAD)


def test_a_runs_base_never_shares_a_name_with_another_runs_head_and_is_held_with_its_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARNESS_TEST_EVIDENCE", str(tmp_path))
    case = prove.load_case("merge")
    base = prove.run_base_of(case, prove.run_branch(case, "x"))

    assert base not in {prove.run_branch(case, "x-base"), prove.run_branch(case, "x")}
    with (
        prove.run_held(case, prove.run_folder(case.name, "x")),
        pytest.raises(SystemExit, match="Another prove command"),
        prove.locked(prove.branch_folder(str(base)), "the base"),
    ):
        pass


def ran_a_session(_run: prove.Run) -> dict[str, Any]:
    return {"session": "ran"}


def test_a_merge_run_whose_pull_request_was_retargeted_after_setup_never_starts_its_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    run = merge_run(repo, monkeypatch, "retargeted")
    github.pulls[run.number]["head"] = run.old_head
    monkeypatch.setattr(prove, "run_session", ran_a_session)
    assert prove.recorded_session(run) == {"session": "ran"}

    github.pulls[run.number]["base"] = "main"

    with pytest.raises(CannotJudgeError, match="now targets main, not the run's own t/merge-base/retargeted"):
        prove.recorded_session(run)


def no_pushes(_branch: str) -> tuple[()]:
    return ()


def no_check_runs(_sha: str, _names: tuple[str, ...], *, every_attempt: bool = False) -> tuple[()]:
    del every_attempt
    return ()


def test_a_merge_run_whose_head_moved_while_it_was_graded_cannot_be_judged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    run = merge_run(repo, monkeypatch, "graded")
    github.pulls[run.number]["head"] = run.old_head
    monkeypatch.setattr(repo, "pushes", no_pushes)
    monkeypatch.setattr(repo, "check_runs", no_check_runs)
    session = Session("", None, None, ended_by_itself=True, exit_status=0, pushed_head="")
    assert prove.graded_merge(run, {}, session, None).verdict

    heads = iter([run.old_head])

    def moved_after_the_first_read(_number: int) -> str:
        return next(heads, "f" * 40)

    monkeypatch.setattr(repo, "head", moved_after_the_first_read)

    with pytest.raises(CannotJudgeError, match="the head moved"):
        prove.graded_merge(run, {}, session, None)


def refusing_the_head(github: FakeGitHub) -> Callable[[str, str], None]:
    def create_branch(branch: str, start: str) -> None:
        if not branch.startswith("t/merge-base/"):
            message = "GitHub refused the head"
            raise GitHubException(message)
        github.create_branch(branch, start)

    return create_branch


def test_a_base_created_before_the_head_failed_is_deleted_by_cleanup_and_the_unconfirmed_head_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    monkeypatch.setattr(repo, "create_branch", refusing_the_head(github))

    with pytest.raises(GitHubException):
        merge_run(repo, monkeypatch, "half")
    ledger = prove.branch_folder(prove.run_branch(prove.load_case("merge"), "half"))
    left = prove.leave_closed(repo, ledger)

    assert "t/merge-base/half" not in github.branches
    assert left == ["setup's branch t/merge/half was never confirmed, so cleanup leaves whatever has that name alone"]


@pytest.mark.parametrize(
    ("base_tip", "merged_into", "deleted"),
    [
        ("c" * 40, "own", True),
        (BASE, "own", True),
        (BASE, None, True),
        ("c" * 40, "main", False),
        ("d" * 40, "own", False),
    ],
    ids=["at-the-merge", "still-at-setup-after-a-merge", "unmerged", "merged-after-a-retarget", "moved-since"],
)
def test_cleanup_deletes_the_runs_base_only_at_setups_commit_or_its_own_pull_requests_merge_into_it_and_never_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base_tip: str, merged_into: str | None, *, deleted: bool
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    run = merge_run(repo, monkeypatch, "merged")
    run_base = github.pulls[run.number]["base"]
    if merged_into is not None:
        github.pulls[run.number] |= {"open": False, "merged": "c" * 40, "base": run_base if merged_into == "own" else "main"}
    github.tips |= {run_base: base_tip, "main": BASE}

    left = prove.leave_closed(repo, run.setup)

    assert (run_base in github.branches, "main" in github.branches) == (not deleted, True)
    assert bool(left) != deleted


@pytest.mark.parametrize("name", [name for name in prove.case_names() if prove.load_case(name).checks is not None])
def test_every_case_that_runs_checks_can_read_the_workflow_it_installs(name: str) -> None:
    assert prove.checks_of(prove.load_case(name)).source.is_file()


DIRECTION_BRANCH = "t/notes/run"
DIRECTION_BASE = "t/notes-base/run"
PLANTED = "d" * 40
SESSION_TIP = "5" * 40


def direction_ledger(github: FakeGitHub, recorded: dict[str, Any]) -> Path:
    ledger = prove.branch_folder(DIRECTION_BRANCH)
    owned = {"branch": DIRECTION_BRANCH, "base": BASE, "run": "run", prove.RUN_BASE: DIRECTION_BASE, prove.CASE_KIND: "direction"}
    prove.save_ledger(ledger, owned | {prove.PREFIX: "Kemoru"} | recorded)
    github.tips[DIRECTION_BASE] = PLANTED
    return ledger


def finished_direction_run(github: FakeGitHub, recorded: dict[str, Any] | None = None) -> Path:
    github.tips[DIRECTION_BRANCH] = SESSION_TIP
    github.pulls[1] = {"branch": DIRECTION_BRANCH, "open": True, "items": [], "head": SESSION_TIP, "base": DIRECTION_BASE}
    done = {prove.DIRECTION_COMMIT: PLANTED, "head": PLANTED, prove.SESSION_HEAD: SESSION_TIP, prove.PULL_REQUESTS: [1]}
    return direction_ledger(github, done | (recorded or {}))


def test_direction_setup_keeps_its_own_prefix_in_its_record_and_writes_it_only_into_its_runs_direction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    written: list[tuple[str, str]] = []

    def put_file(path: str, text: str, branch: str, message: str) -> str:
        written.append((branch, text))
        return github.put_file(path, text, branch, message)

    monkeypatch.setattr(repo, "put_file", put_file)
    case = prove.load_case("direction-read")
    ledger = tmp_path / "ledger"

    prove.prepare_direction_branches(case, repo, DIRECTION_BRANCH, ledger, "run")

    word = prove.created_on_github(ledger)[prove.PREFIX]
    assert [branch for branch, _ in written] == [DIRECTION_BASE]
    assert f"`{word}: `" in written[0][1]
    assert github.tips[DIRECTION_BRANCH] == github.tips[DIRECTION_BASE]


def test_direction_cleanup_deletes_the_head_branch_at_the_sessions_recorded_tip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    ledger = finished_direction_run(github)

    assert prove.leave_closed(repo, ledger) == []
    assert not github.branches
    assert not github.pulls[1]["open"]


def test_direction_cleanup_leaves_a_head_branch_recreated_at_a_commit_neither_setup_nor_the_session_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    ledger = finished_direction_run(github)
    github.tips[DIRECTION_BRANCH] = "9" * 40

    left = prove.leave_closed(repo, ledger)

    assert DIRECTION_BRANCH in github.branches
    assert any(DIRECTION_BRANCH in problem for problem in left)


def test_regrading_a_direction_run_records_nothing_it_sees_on_github_now(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    ledger = finished_direction_run(github)
    github.tips[DIRECTION_BRANCH] = "9" * 40
    before = prove.created_on_github(ledger)

    def opened_pull(number: int) -> OpenedPull:
        return OpenedPull(address(number), DIRECTION_BASE, ("Kemoru: add the notes",), NOW, merged=False)

    monkeypatch.setattr(repo, "opened_pull", opened_pull)
    case = prove.load_case("direction-read")
    subject = Subject("replay", replay=case.replays["follows"].path)
    run = prove.Run(
        case,
        "read-rule",
        subject,
        Guard((), Path("/nonexistent")),
        repo,
        INSTALLATION,
        tmp_path,
        ledger,
        DIRECTION_BRANCH,
        0,
        PLANTED,
    )
    session = Session("", None, None, ended_by_itself=True, exit_status=0, pushed_head="")

    result = prove.graded_direction(run, {}, session, None)

    assert result.verdict == "proven"
    assert prove.created_on_github(ledger) == before


def test_direction_cleanup_closes_only_the_pull_requests_its_run_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    ledger = finished_direction_run(github)
    github.pulls[2] = {"branch": DIRECTION_BRANCH, "open": True, "items": [], "head": SESSION_TIP, "base": DIRECTION_BASE}

    left = prove.leave_closed(repo, ledger)

    assert (github.pulls[1]["open"], github.pulls[2]["open"]) == (False, True)
    assert any("#2" in problem for problem in left)


@pytest.mark.parametrize(
    ("writing", "deleted"),
    [(prove.WRITING_RUN_BASE, set[str]()), ("direction file", {DIRECTION_BASE}), ("branch", {DIRECTION_BASE})],
)
def test_an_interrupted_direction_setup_deletes_only_the_branches_it_confirmed_at_the_commits_it_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writing: str, deleted: set[str]
) -> None:
    github = FakeGitHub()
    repo = offline_tester(monkeypatch, tmp_path, github)
    confirmed = {prove.DIRECTION_COMMIT: PLANTED} if writing == "branch" else {}
    ledger = direction_ledger(github, {prove.WRITING: writing} | confirmed)
    github.tips[DIRECTION_BASE] = PLANTED if writing == "branch" else BASE
    github.tips[DIRECTION_BRANCH] = BASE

    left = prove.leave_closed(repo, ledger)

    assert {DIRECTION_BASE, DIRECTION_BRANCH} - github.branches == deleted
    assert bool(left) == (writing != "direction file")


def test_a_pull_requests_titles_are_read_from_its_timeline_from_the_title_it_was_opened_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    renamed = {"event": "renamed", "rename": {"from": "Add the notes", "to": "Kemoru: add the notes"}}

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/timeline"):
            return httpx.Response(200, json=[{"event": "committed"}, renamed], request=request)
        pull = a_pull_request(7) | {"title": "Kemoru: add the notes"}
        return httpx.Response(200, json=pull, request=request)

    repo = repository_answering(monkeypatch, tmp_path / "writes.jsonl", answer)

    assert repo.opened_pull(7).titles == ("Add the notes", "Kemoru: add the notes")
