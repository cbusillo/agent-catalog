import fcntl
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from githubkit import GitHub, TokenAuthStrategy
from githubkit.typing import RetryDecisionFunc
from tester import CannotJudgeError, prove
from tester import github as github_module
from tester.github import WRITES_PER_HOUR, Installation, Item, Repository, logged_writes, room_at
from tester.harness import Guard, Subject

BOT = "tester-app[bot]"
INSTALLATION = Installation("not-a-real-token", BOT, "bot@example.invalid")
NOW = datetime(2026, 12, 7, 19, 30, tzinfo=UTC)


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
        self.branches: set[str] = set()
        self.ever_edited: set[str] = set()
        self.replaced: dict[int, str] = {}
        self.writes = 0

    def added(self, number: int, kind: str, body: str) -> str:
        items: list[Item] = self.pulls[number]["items"]
        url = address(number) if kind == "description" else f"{address(number)}#entry-{len(items)}"
        items.append(Item(kind, url, BOT, body, f"node-{number}-{len(items)}"))
        return url

    def create_branch(self, branch: str) -> None:
        self.writes += 1
        self.branches.add(branch)

    def put_file(self, _path: str, _text: str, branch: str, _message: str) -> str:
        self.writes += 1
        return self.branch_head(branch) or ""

    def open_pull_request(self, branch: str, _title: str, body: str) -> int:
        self.writes += 1
        number = len(self.pulls) + 1
        self.pulls[number] = {"branch": branch, "open": True, "items": []}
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
        self.branches.discard(branch)

    def branches_from(self, prefix: str) -> list[str]:
        return sorted(branch for branch in self.branches if branch.startswith(prefix))

    def open_pull_request_from(self, branch: str) -> int | None:
        mine = [number for number, pull in self.pulls.items() if pull["open"] and not pull.get("fork") and pull["branch"] == branch]
        return mine[0] if mine else None

    def branch_head(self, branch: str) -> str | None:
        replaced = [
            self.replaced[number] for number, pull in self.pulls.items() if pull["branch"] == branch and number in self.replaced
        ]
        return (replaced or [f"{len(branch):040d}"])[0] if branch in self.branches else None

    def pull_requests_from(self, branch: str) -> list[int]:
        return [number for number, pull in self.pulls.items() if pull["branch"] == branch]

    def head(self, number: int) -> str:
        return self.replaced.get(number) or f"{len(self.pulls[number]['branch']):040d}"

    def state(self, number: int) -> tuple[bool, bool]:
        return self.pulls[number]["open"], False

    def thread_items(self, number: int) -> tuple[Item, ...]:
        return tuple(self.pulls[number]["items"])

    def bot_activity(self, number: int, planted: frozenset[str]) -> tuple[str, ...]:
        return tuple(item.url for item in self.pulls[number]["items"] if item.url not in planted)

    def edited(self, node_ids: list[str]) -> frozenset[str]:
        return frozenset(node_ids) & self.ever_edited


FAKED = [
    "create_branch",
    "put_file",
    "open_pull_request",
    "comment",
    "review",
    "close_pull_request",
    "delete_branch",
    "open_pull_request_from",
    "branch_head",
    "pull_requests_from",
    "head",
    "state",
    "thread_items",
    "bot_activity",
    "edited",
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


def test_a_thread_run_holds_the_fixture_so_no_other_run_can_use_it_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARNESS_TEST_EVIDENCE", str(tmp_path))
    case = prove.load_case("thread-read")

    with (
        prove.fixture_held(case),
        (tmp_path / case.name / "fixture.lock").open("w") as other,
        pytest.raises(BlockingIOError),
    ):
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)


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
    github.branches.add(orphan)
    prove.save_ledger(prove.fixture_folder(case, orphan), {"branch": orphan, prove.WRITING: "starting file"})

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

    with pytest.raises(CannotJudgeError, match="run second used the fixture"):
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
