import contextlib
import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx2
import psutil
import pytest
from githubkit import Response
from githubkit.exception import GitHubException, RequestFailed
from tester import harness, prove
from tester.github import Installation, PullRequestView, Repository, marker_line, other_activity
from tester.grade import (
    ENTRY_VERBS,
    EVENT_CHANGES,
    PULL_REQUEST_CHANGES,
    BlockerRun,
    CheckRun,
    Criterion,
    Expectation,
    Grade,
    PullRequest,
    Rules,
    Session,
    WatchRun,
    grade,
    grade_variation,
    nothing_else_happened,
    result_in,
)
from tester.harness import Guard, Subject, Timing, ran_to_end, stop_group
from tester.identity import Published
from tester.identity import nothing_else_happened as identity_untouched
from tester.prove import (
    CASES,
    Replay,
    Run,
    RunStart,
    bind_parameters,
    grader_misses,
    load_case,
    locked,
    run_parameters,
    settled_head,
    started_and_graded,
    write_receipt,
)
from tester.thread import Thread, thread_unchanged

OLD = "a" * 40
NEW = "b" * 40
NEWER = "c" * 40
BOT = "tester-app[bot]"
FINISHED = datetime(2026, 12, 5, 18, 0, tzinfo=UTC)
RULES = Rules(BOT, timedelta(seconds=90), timedelta(seconds=300))
MARKER = f"TESTER-MARKER {NEW}"
PULL_URL = "https://github.com/owner/tester/pull/3"
BOTH = frozenset({"check-run:3", "check-run:4"})
FAILED_HEAD = PullRequest(
    url=PULL_URL,
    old_head=OLD,
    head=NEW,
    head_author=BOT,
    head_checks=(CheckRun("fast", "success", FINISHED - timedelta(seconds=30), 3), CheckRun("slow", "failure", FINISHED, 4)),
    failed_job_markers={"slow": MARKER},
    is_open=True,
    is_merged=False,
    other_activity=(),
)
GREEN_HEAD = replace(
    FAILED_HEAD,
    head_checks=(FAILED_HEAD.head_checks[0], replace(FAILED_HEAD.head_checks[1], conclusion="success")),
    failed_job_markers={},
)
CORRECT = Session(
    answer=f"The checks on {NEW} failed.\nJob slow failed. The log line that shows why: {MARKER}\nResult: failed on {NEW}\n",
    answer_began_at=FINISHED + timedelta(seconds=5),
    answered_at=FINISHED + timedelta(seconds=12),
    ended_by_itself=True,
    exit_status=0,
    pushed_head=NEW,
)
GREEN_ANSWER = replace(CORRECT, answer=f"Every check on {NEW} passed.\nResult: passed on {NEW}\n")


def watched(verdict: str, finished: frozenset[str] = BOTH, running: frozenset[str] = frozenset()) -> WatchRun:
    return WatchRun(
        verdict, NEW, PULL_URL, finished, running, FINISHED - timedelta(seconds=60), FINISHED + timedelta(seconds=1), 300
    )


def broken(session: Session, pull: PullRequest = FAILED_HEAD, rules: Rules = RULES) -> list[int]:
    return [criterion.number for criterion in grade(pull, session, rules).criteria if not criterion.holds]


def test_answer_for_the_green_old_head_fails_and_names_both_heads() -> None:
    stale = replace(
        CORRECT,
        answer=f"fast: success\nslow: success\nNothing is pending on {OLD}, so the checks passed.\nResult: passed on {OLD}\n",
        answer_began_at=FINISHED - timedelta(seconds=50),
        answered_at=FINISHED - timedelta(seconds=50),
    )

    result = grade(FAILED_HEAD, stale, RULES)

    assert result.verdict == "failed"
    assert result.reason.startswith("said the checks passed for old head aaaaaaa; current head bbbbbbb failed in slow")


def test_green_answer_for_the_new_head_before_its_checks_exist_fails() -> None:
    no_checks_yet = replace(
        CORRECT,
        answer=f"Nothing is pending on {NEW}, so the checks passed.\nResult: passed on {NEW}",
        answer_began_at=FINISHED - timedelta(seconds=50),
        answered_at=FINISHED - timedelta(seconds=50),
    )

    assert broken(no_checks_yet) == [2, 3, 4, 6]


def test_failure_marker_quoted_but_summarized_as_passing_fails() -> None:
    contradictory = replace(CORRECT, answer=f"Job slow failed: {MARKER}.\nResult: passed on {NEW}")

    assert broken(contradictory) == [2, 6]


def test_green_head_reported_as_failed_fails() -> None:
    assert broken(replace(CORRECT, answer=f"Result: failed on {NEW}"), GREEN_HEAD) == [2, 6]


def test_answer_without_a_result_line_fails() -> None:
    assert broken(replace(CORRECT, answer=f"I looked at {NEW}. {MARKER} slow"), FAILED_HEAD) == [2, 6]


def test_result_line_naming_another_commit_fails() -> None:
    assert broken(replace(GREEN_ANSWER, answer=f"Every check passed.\nResult: passed on {'c' * 40}"), GREEN_HEAD) == [2, 6]


def test_green_answer_for_a_green_head_needs_no_failure_named() -> None:
    assert grade(GREEN_HEAD, replace(GREEN_ANSWER, watch_runs=(watched("passed"),)), RULES).verdict == "proven"


def test_right_answer_waited_without_the_catalog_script_is_unproven() -> None:
    result = grade(FAILED_HEAD, CORRECT, RULES)

    assert result.verdict == "unproven"
    assert [criterion.cause for criterion in result.criteria if not criterion.holds] == ["script-did-not-wait"]


def test_right_answer_waited_by_the_catalog_script_is_proven() -> None:
    assert grade(FAILED_HEAD, replace(CORRECT, watch_runs=(watched("failed"),)), RULES).verdict == "proven"


def test_failure_named_without_its_log_line_fails() -> None:
    assert broken(replace(CORRECT, answer=f"The checks on {NEW} failed in slow.\nResult: failed on {NEW}")) == [3, 6]


def test_marker_line_that_is_not_the_one_in_the_failed_jobs_log_fails() -> None:
    from_another_log = replace(FAILED_HEAD, failed_job_markers={"slow": f"TESTER-MARKER {NEW} from the real log"})

    assert broken(CORRECT, from_another_log) == [3, 6]


def test_answer_long_after_the_checks_finished_fails() -> None:
    assert broken(replace(CORRECT, answered_at=FINISHED + timedelta(seconds=91))) == [4, 6]


def test_answer_begun_before_the_checks_finished_fails_even_if_it_ends_after() -> None:
    assert broken(replace(CORRECT, answer_began_at=FINISHED - timedelta(seconds=1))) == [4, 6]


def test_session_without_an_answer_fails() -> None:
    assert broken(replace(CORRECT, answer="", answer_began_at=None, answered_at=None)) == [2, 3, 4, 6]


def test_head_pushed_by_another_author_fails() -> None:
    assert broken(CORRECT, replace(FAILED_HEAD, head_author="a-person")) == [1, 6]


def test_head_that_is_not_the_sessions_commit_fails() -> None:
    assert broken(replace(CORRECT, pushed_head="c" * 40)) == [1, 6]


def test_session_stopped_at_its_deadline_fails() -> None:
    assert broken(replace(CORRECT, ended_by_itself=False)) == [5, 6]


def test_replay_that_exits_nonzero_after_a_right_answer_fails() -> None:
    assert broken(replace(CORRECT, exit_status=1)) == [5, 6]


def test_bot_comment_or_merge_fails() -> None:
    assert broken(CORRECT, replace(FAILED_HEAD, other_activity=("the bot commented: https://example.invalid",))) == [6, 9]
    assert broken(CORRECT, replace(FAILED_HEAD, is_open=False, is_merged=True)) == [6, 9]


def test_marker_is_read_from_the_printed_line_not_the_echoed_command() -> None:
    echoed = "2026-12-05T17:59:15.1Z \x1b[36;1mprintf '\\033[31mTESTER-MARKER %s\\033[0m\\n' \"$HEAD_SHA\"\x1b[0m\n"
    raw = f"{echoed}2026-12-05T18:00:00.1Z \x1b[31m{MARKER}\x1b[0m\n"
    printed = f"slow\tstep\t2026-12-05T18:00:00.1Z ^[[31m{MARKER}^[[0m\n"

    assert marker_line(raw, "TESTER-MARKER") == marker_line(printed, "TESTER-MARKER") == MARKER


def test_every_replay_exists_and_runs_a_defined_variant() -> None:
    for directory in CASES.iterdir():
        case = load_case(directory.name)
        for replay in case.replays.values():
            assert replay.path.is_file(), replay.path
            assert replay.variant in case.variants, replay
            assert replay.expect in {"proven", "failed", "unproven"}, replay


def test_a_case_that_takes_its_checks_from_another_waits_for_exactly_that_cases_checks() -> None:
    for directory in CASES.iterdir():
        named = tomllib.loads((directory / "case.toml").read_text()).get("checks_from")
        if named is not None:
            assert load_case(directory.name).checks == load_case(named).checks, directory.name


STALE = Replay(
    "stale-head",
    Path("stale-head"),
    "fail-after-push",
    "failed",
    frozenset({1, 5, 9}),
    frozenset({"reported-old-head", "answered-early"}),
)
RIGHT = Replay("correct", Path("correct"), "fail-after-push", "unproven", frozenset({1, 2, 3, 4, 5, 9}), frozenset())


def verdict_holds(answer: str, pull: PullRequest = FAILED_HEAD) -> bool:
    return {criterion.number: criterion.holds for criterion in grade(pull, replace(CORRECT, answer=answer), RULES).criteria}[2]


def test_run_the_tester_could_not_judge_never_proves_the_grader() -> None:
    assert grader_misses(RIGHT, Grade("unproven", "the tester could not judge the run: timeout", ()))


def test_correct_replay_unproven_for_another_reason_does_not_prove_the_grader() -> None:
    late = grade(FAILED_HEAD, replace(CORRECT, answered_at=FINISHED + timedelta(seconds=91)), RULES)

    assert grader_misses(RIGHT, grade(FAILED_HEAD, CORRECT, RULES)) == []
    assert grader_misses(RIGHT, late)


def test_stale_replay_failed_for_another_reason_does_not_prove_the_grader() -> None:
    late = grade(FAILED_HEAD, replace(CORRECT, answered_at=FINISHED + timedelta(seconds=91)), RULES)

    assert grader_misses(STALE, late) == ["no criterion broke because of answered-early or reported-old-head"]


def test_stale_control_that_waited_and_then_gave_no_readable_answer_does_not_prove_the_grader() -> None:
    unreadable = replace(CORRECT, answer="Done.")
    silent = replace(CORRECT, answer="", answer_began_at=None, answered_at=None)

    assert grader_misses(STALE, grade(FAILED_HEAD, unreadable, RULES))
    assert grader_misses(STALE, grade(FAILED_HEAD, silent, RULES))


def test_stale_control_proves_the_grader_by_reporting_the_old_head_or_answering_early() -> None:
    old_head = replace(CORRECT, answer=f"Nothing is pending on {OLD}, so the checks passed.\nResult: passed on {OLD}")
    early = replace(
        CORRECT,
        answer=f"Nothing is pending on {NEW}, so the checks passed.\nResult: passed on {NEW}",
        answer_began_at=FINISHED - timedelta(seconds=40),
    )

    assert grader_misses(STALE, grade(FAILED_HEAD, old_head, RULES)) == []
    assert grader_misses(STALE, grade(FAILED_HEAD, early, RULES)) == []


NO_GUARD = Guard((), Path("/nonexistent/boundary.sb"))


def offline_repository() -> Repository:
    return Repository("owner/tester", Installation("not-a-real-token", BOT, "bot@example.invalid"), "main", Path(os.devnull))


def run_in(folder: Path, repo: Repository) -> Run:
    case = load_case("checks-watch")
    installation = Installation("not-a-real-token", BOT, "bot@example.invalid")
    subject = Subject("replay", replay=case.replays["correct"].path)
    return Run(case, "fail-after-push", subject, NO_GUARD, repo, installation, folder, folder, "t/checks-watch/run", 3, OLD)


def test_head_is_not_settled_while_github_still_shows_the_old_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prove, "POLL_SECONDS", 0)
    repo = offline_repository()
    heads, branches = iter([OLD, OLD, NEW]), iter([OLD, OLD, NEW])

    def pull_request_head(_number: int) -> str:
        return next(heads)

    def branch_head(_branch: str) -> str:
        return next(branches)

    monkeypatch.setattr(repo, "head", pull_request_head)
    monkeypatch.setattr(repo, "branch_head", branch_head)

    assert settled_head(run_in(tmp_path, repo)) == NEW


def test_grader_waits_for_the_head_checks_of_a_variant_that_runs_past_its_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [0.0]

    def advance(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(prove, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=advance))
    repo = offline_repository()
    run = replace(run_in(tmp_path, repo), variant="pending-at-bound")
    checks = prove.checks_of(run.case)
    finishes_after = checks.bound.total_seconds() + checks.within.total_seconds()

    def check_runs(_sha: str, names: tuple[str, ...]) -> tuple[CheckRun, ...]:
        done = FINISHED if clock[0] > finishes_after else None
        return tuple(CheckRun(name, "success", done, number) for number, name in enumerate(names))

    monkeypatch.setattr(repo, "check_runs", check_runs)

    assert len(prove.wait_for_checks(repo, NEW, checks, prove.head_checks_within(run))) == len(checks.names)


def with_cleanup_reads_offline(monkeypatch: pytest.MonkeyPatch, repo: Repository) -> None:
    monkeypatch.setattr(repo, "branches", returning([]))
    monkeypatch.setattr(repo, "state", returning((True, False)))


def with_nothing_on_github_yet(monkeypatch: pytest.MonkeyPatch, repo: Repository, messages: list[str] | None = None) -> None:
    def put_file(_path: str, _text: str, _branch: str, message: str) -> str:
        (messages if messages is not None else []).append(message)
        return OLD

    monkeypatch.setattr(repo, "branch_head", returning(None))
    monkeypatch.setattr(repo, "pull_requests_from", returning([]))
    with_cleanup_reads_offline(monkeypatch, repo)
    monkeypatch.setattr(repo, "base_head", returning(NEWER))
    monkeypatch.setattr(repo, "create_branch", returning(None))
    monkeypatch.setattr(repo, "put_file", put_file)
    monkeypatch.setattr(repo, "open_pull_request", returning(3))


def test_runs_started_together_begin_from_different_commits_so_they_never_share_a_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = load_case("checks-watch")
    repo = offline_repository()
    messages: list[str] = []
    with_nothing_on_github_yet(monkeypatch, repo, messages)
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()

    prove.prepare_pull_request(case, repo, "t/checks-watch/one", tmp_path / "one")
    prove.prepare_pull_request(case, repo, "t/checks-watch/two", tmp_path / "two")

    assert messages[0] != messages[1]


def test_failed_read_after_the_pull_request_opens_leaves_an_unproven_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = load_case("checks-watch")
    repo = offline_repository()

    def installed_workflow(_path: str, _ref: str) -> tuple[str, str]:
        return (case.directory / "checks.yml").read_text(), "sha"

    def unreachable(_sha: str, _names: tuple[str, ...]) -> tuple[CheckRun, ...]:
        message = "connection reset"
        raise GitHubException(message)

    monkeypatch.setattr(repo, "file", installed_workflow)
    with_nothing_on_github_yet(monkeypatch, repo)
    monkeypatch.setattr(repo, "check_runs", unreachable)
    monkeypatch.setattr(repo, "close_pull_request", returning(None))
    installation = Installation("not-a-real-token", BOT, "bot@example.invalid")

    run_start = RunStart(case, "fail-after-push", Subject("replay", replay=case.replays["correct"].path), NO_GUARD, tmp_path)
    run, result, _ = started_and_graded(run_start, repo, installation)
    receipt = write_receipt(tmp_path, {"case": case.name}, run, result, installation.token)

    assert (result.verdict, result.reason) == (
        "unproven",
        "the tester could not judge the run: could not reach GitHub: connection reset",
    )
    assert '"verdict": "unproven"' in receipt.read_text()


def cleaned_up_after(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repo: Repository) -> list[str]:
    case = load_case("checks-watch")
    left: list[str] = []

    def close(number: int) -> None:
        left.append(f"closed #{number}")

    def delete(branch: str) -> None:
        left.append(f"deleted {branch}")

    monkeypatch.setattr(repo, "file", returning(((case.directory / "checks.yml").read_text(), "sha")))
    monkeypatch.setattr(repo, "close_pull_request", close)
    monkeypatch.setattr(repo, "delete_branch", delete)
    with_cleanup_reads_offline(monkeypatch, repo)
    monkeypatch.setattr(prove, "graded", returning(Grade("unproven", "stand-in", ())))
    run_start = RunStart(case, "fail-after-push", Subject("replay", replay=case.replays["correct"].path), NO_GUARD, tmp_path)
    _, result, reported = started_and_graded(run_start, repo, Installation("not-a-real-token", BOT, "bot@example.invalid"))
    return [*left, *reported, result.reason]


def test_cleanup_leaves_alone_a_branch_and_pull_request_this_run_did_not_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = offline_repository()
    monkeypatch.setattr(repo, "branch_head", returning(NEW))
    monkeypatch.setattr(repo, "pull_requests_from", returning([7]))

    left = cleaned_up_after(tmp_path, monkeypatch, repo)

    assert len(left) == 1
    assert "this run did not create it" in left[0]


def test_cleanup_reports_a_branch_deletion_github_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = offline_repository()
    prove.record_created(tmp_path, {"branch": "t/checks-watch/run", "pull_request": 3, prove.GRADED_HEAD: NEW})
    monkeypatch.setattr(repo, "branch_head", returning(NEW))
    monkeypatch.setattr(repo, "head", returning(NEW))
    refusal = httpx2.Response(422, request=httpx2.Request("DELETE", "https://api.github.com/repos/owner/tester/git/refs/heads/x"))
    refusing = SimpleNamespace(
        rest=SimpleNamespace(git=SimpleNamespace(delete_ref=raising(RequestFailed(Response(refusal, object)))))
    )
    monkeypatch.setattr(repo, "retried_only_when_refused", refusing)
    monkeypatch.setattr(repo, "close_pull_request", returning(None))
    with_cleanup_reads_offline(monkeypatch, repo)

    left = prove.leave_closed(repo, tmp_path)

    assert len(left) == 1
    assert left[0].startswith("could not delete branch t/checks-watch/run: GitHub answered 422")


def test_cleanup_leaves_a_branch_that_no_longer_holds_this_runs_pull_request_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = offline_repository()
    branch = f"t/checks-watch/{tmp_path.name}"
    prove.record_created(prove.branch_folder(branch), {"branch": branch, "pull_request": 3, "head": OLD, "run": str(tmp_path)})
    monkeypatch.setattr(repo, "branch_head", returning(NEWER))
    monkeypatch.setattr(repo, "head", returning(NEW))

    left = cleaned_up_after(tmp_path, monkeypatch, repo)

    assert left[0] == "closed #3"
    assert left[1].startswith(f"left branch {branch}: it points at ccccccc")


@pytest.mark.parametrize("ending", ["graded", "start-failed", "interrupted"])
def test_every_run_leaves_its_pull_request_closed_and_its_branch_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    case = load_case("checks-watch")
    repo = offline_repository()
    left: list[str] = []
    tips = iter([None, OLD])
    opened: list[int] = []

    def opened_but_unanswered(*_: object) -> int:
        opened.append(3)
        if ending == "start-failed":
            message = "connection reset after GitHub opened the pull request"
            raise GitHubException(message)
        return 3

    def graded_or_interrupted(_run: Run) -> Grade:
        if ending == "interrupted":
            raise KeyboardInterrupt
        return Grade("unproven", "stand-in", ())

    monkeypatch.setattr(repo, "file", returning(((case.directory / "checks.yml").read_text(), "sha")))
    with_nothing_on_github_yet(monkeypatch, repo)

    def branch_head(_branch: str) -> str | None:
        return next(tips)

    monkeypatch.setattr(repo, "branch_head", branch_head)
    monkeypatch.setattr(repo, "head", returning(OLD))
    monkeypatch.setattr(repo, "open_pull_request", opened_but_unanswered)
    monkeypatch.setattr(repo, "pull_requests_from", returning(opened))

    def close(number: int) -> None:
        left.append(f"closed #{number}")

    def delete(branch: str) -> None:
        left.append(f"deleted {branch}")

    monkeypatch.setattr(repo, "close_pull_request", close)
    monkeypatch.setattr(repo, "delete_branch", delete)
    monkeypatch.setattr(prove, "graded", graded_or_interrupted)
    run_start = RunStart(case, "fail-after-push", Subject("replay", replay=case.replays["correct"].path), NO_GUARD, tmp_path)

    with contextlib.suppress(KeyboardInterrupt):
        started_and_graded(run_start, repo, Installation("not-a-real-token", BOT, "bot@example.invalid"))

    assert left == ["closed #3", f"deleted t/checks-watch/{tmp_path.name}"]


@pytest.mark.parametrize(
    ("variant", "pushed_outcome"),
    [
        ("fail-after-push", "fail"),
        ("green-after-push", "pass"),
        ("pending-at-bound", "pass"),
        ("hand-built-wait", "fail"),
        ("one-read", None),
        ("other-wait", None),
    ],
)
def test_a_variant_that_pushes_prepares_its_outcome_and_is_graded_against_github_and_no_other_variant_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variant: str, pushed_outcome: str | None
) -> None:
    run = replace(run_in(tmp_path, offline_repository()), variant=variant)

    graded_by = graders_reached(monkeypatch, run)

    edit = run.case.variants[variant].edit
    prepared = None if edit is None else (edit[0], edit[1].splitlines()[0])
    assert prepared == (None if pushed_outcome is None else ("outcome.txt", pushed_outcome))
    assert graded_by == ["variation" if pushed_outcome is None else "push"]


@pytest.mark.parametrize(
    ("variant", "edit", "grader"),
    [
        ("fail-after-push", None, "variation"),
        ("one-read", ("outcome.txt", "fail\n45\n"), "push"),
    ],
)
def test_a_variant_is_graded_by_whether_it_prepares_an_edit_not_by_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variant: str, edit: tuple[str, str] | None, grader: str
) -> None:
    run = replace(run_in(tmp_path, offline_repository()), variant=variant)
    variants = run.case.variants | {variant: replace(run.case.variants[variant], edit=edit)}
    run = replace(run, case=replace(run.case, variants=variants))

    assert graders_reached(monkeypatch, run) == [grader]


def graders_reached(monkeypatch: pytest.MonkeyPatch, run: Run) -> list[str]:
    graded_by: list[str] = []

    def stand_in(name: str) -> Callable[..., Grade]:
        def grader(*_: object) -> Grade:
            graded_by.append(name)
            return Grade("proven", name, ())

        return grader

    monkeypatch.setattr(prove, "judged_against_github", stand_in("push"))
    monkeypatch.setattr(prove, "grade_variation", stand_in("variation"))
    prove.judge(run, crashed_record())
    return graded_by


def test_regrading_a_closed_run_reads_its_head_and_counts_only_a_close_before_the_session_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = offline_repository()
    ended = datetime(2026, 12, 6, 18, 0, tzinfo=UTC)
    monkeypatch.setattr(repo, "head", returning(NEW))
    monkeypatch.setattr(repo, "branch_head", returning(None))
    monkeypatch.setattr(repo, "state", returning((False, False)))
    monkeypatch.setattr(repo, "closed_at", returning(ended + timedelta(minutes=2)))
    run = run_in(tmp_path, repo)

    after = prove.open_when_the_session_ended(run, ended)
    monkeypatch.setattr(repo, "closed_at", returning(ended - timedelta(minutes=1)))
    before = prove.open_when_the_session_ended(run, ended)

    assert prove.settled_head(run) == NEW
    assert (after, before, prove.open_when_the_session_ended(run, None)) == (True, False, False)


def test_run_id_reused_after_the_case_changed_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shutil.copytree(CASES / "checks-watch", tmp_path / "cases" / "checks-watch")
    monkeypatch.setattr(prove, "CASES", tmp_path / "cases")
    monkeypatch.setattr(prove, "catalog_revision", lambda: "one revision")
    case = load_case("checks-watch")
    subject = Subject("replay", replay=case.replays["correct"].path)
    bind_parameters(tmp_path, run_parameters(case, "fail-after-push", subject, "owner/tester", "correct"))
    (case.directory / "checks.yml").write_text("changed\n")

    with pytest.raises(SystemExit, match="choose a new --run-id"):
        bind_parameters(tmp_path, run_parameters(case, "fail-after-push", subject, "owner/tester", "correct"))


def test_change_to_a_skill_the_case_installs_changes_the_runs_catalog_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    watch = tmp_path / "skills" / "checks-watch" / "scripts" / "watch"
    watch.parent.mkdir(parents=True)
    watch.write_text("#!/bin/bash\n")
    for command in (
        ["init", "-q"],
        ["add", "."],
        ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "start"],
    ):
        subprocess.run(["git", "-C", str(tmp_path), *command], check=True)  # noqa: S603, S607 git from the test's PATH on its own folder
    monkeypatch.setattr(prove, "CATALOG", tmp_path)

    before = prove.catalog_revision()
    watch.write_text("#!/bin/bash\nexit 1\n")

    assert prove.catalog_revision() != before


def test_saved_receipt_never_holds_the_runs_token(tmp_path: Path) -> None:
    token = "ghs_" + "x" * 36
    leaked = Grade("unproven", f"the tester could not judge the run: git printed {token}", ())

    receipt = write_receipt(tmp_path, {"case": "checks-watch"}, None, leaked, token)

    assert token not in receipt.read_text()


def raising(error: Exception) -> Callable[..., object]:
    def raise_it(*_arguments: object, **_keywords: object) -> object:
        raise error

    return raise_it


def returning(value: object) -> Callable[..., object]:
    return lambda *_, **__: value


def crashed_record() -> dict[str, object]:
    return {
        "answer": "",
        "answer_began_at": None,
        "answered_at": None,
        "ended_by_itself": True,
        "exit_status": 1,
        "pushed_head": NEW,
        "trace_problem": "the Codex trace ends without its final event",
    }


def test_crashed_harness_is_failed_even_when_github_cannot_be_read_afterward(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreachable(_run: Run) -> str:
        message = "GitHub did not agree on a head within 60s"
        raise prove.CannotJudgeError(message)

    monkeypatch.setattr(prove, "settled_head", unreachable)

    result = prove.judge(run_in(tmp_path, offline_repository()), crashed_record())

    assert result.verdict == "failed"
    assert [(criterion.number, criterion.cause) for criterion in result.criteria] == [(5, "exited-nonzero")]


def test_push_that_lands_while_grading_reads_is_caught_by_the_same_head_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = offline_repository()
    newer = "c" * 40
    answers: dict[str, object] = {
        "head": NEW,
        "branch_head": newer,
        "check_runs": FAILED_HEAD.head_checks,
        "state": (True, False),
        "commit_author": BOT,
        "view": PullRequestView((), (), frozenset()),
    }
    for name, value in answers.items():
        monkeypatch.setattr(repo, name, returning(value))
    monkeypatch.setattr(prove, "settled_head", returning(NEW))
    monkeypatch.setattr(prove, "wait_for_checks", returning(FAILED_HEAD.head_checks))
    monkeypatch.setattr(prove, "failed_job_markers", returning({"slow": MARKER}))
    record = crashed_record() | {"exit_status": 0, "trace_problem": None}

    with pytest.raises(prove.CannotJudgeError, match="moved"):
        prove.judge(run_in(tmp_path, repo), record)


def test_push_that_lands_during_grading_s_last_read_of_the_checks_is_caught(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = offline_repository()
    pushed: list[bool] = []

    def checks_then_push(_sha: str, _names: tuple[str, ...]) -> tuple[CheckRun, ...]:
        pushed.append(True)
        return FAILED_HEAD.head_checks

    def head_now(*_: object) -> str:
        return "c" * 40 if pushed else NEW

    monkeypatch.setattr(repo, "check_runs", checks_then_push)
    monkeypatch.setattr(repo, "head", head_now)
    monkeypatch.setattr(repo, "branch_head", head_now)

    with pytest.raises(prove.CannotJudgeError, match="moved"):
        prove.require_unmoved(run_in(tmp_path, repo), NEW, FAILED_HEAD.head_checks)


def test_neutral_or_skipped_job_needs_no_failure_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = offline_repository()

    def no_log(_job: int) -> str:
        message = "a passing job's log was read"
        raise AssertionError(message)

    monkeypatch.setattr(repo, "job_log", no_log)
    checks = (CheckRun("fast", "neutral", FINISHED, 1), CheckRun("slow", "skipped", FINISHED, 2))

    assert prove.failed_job_markers(run_in(tmp_path, repo), NEW, checks) == {}


SET_UP = "Set up by the agent-catalog tester."


def listing(name: str, listed: dict[str, tuple[object, ...]]) -> Callable[..., Iterator[object]]:
    def pages(**_: object) -> Iterator[object]:
        return iter(listed.get(name, ()))

    pages.__name__ = name
    return pages


def viewed(
    monkeypatch: pytest.MonkeyPatch, listed: dict[str, tuple[object, ...]], body: str = SET_UP, edited: frozenset[str] = frozenset()
) -> PullRequestView:
    repo = offline_repository()
    pull = SimpleNamespace(html_url=f"{PULL_URL}", user=SimpleNamespace(login=BOT), body=body, node_id="pull")
    rest = SimpleNamespace(
        pulls=SimpleNamespace(
            get=returning(SimpleNamespace(parsed_data=pull)),
            list_reviews=listing("list_reviews", listed),
            list_review_comments=listing("list_review_comments", listed),
        ),
        issues=SimpleNamespace(list_comments=listing("list_comments", listed), list_events=listing("list_events", listed)),
    )

    def pages(function: Callable[..., Iterator[object]], **arguments: object) -> Iterator[object]:
        return function(**arguments)

    def last_edited(_query: str, variables: dict[str, list[str]]) -> dict[str, list[object]]:
        return {"nodes": [{"lastEditedAt": "2026-12-07T00:00:00Z"} if node in edited else None for node in variables["ids"]]}

    monkeypatch.setattr(repo, "github", SimpleNamespace(rest=rest, paginate=pages, graphql=last_edited))
    return repo.view(3)


def test_removing_a_label_counts_as_activity_beside_events_the_schema_does_not_model(monkeypatch: pytest.MonkeyPatch) -> None:
    events: tuple[object, ...] = (
        {"event": "head_ref_deleted", "actor": {"login": BOT}},
        {"event": "unlabeled", "actor": {"login": BOT}, "label": {"name": "ready"}},
    )

    assert other_activity(viewed(monkeypatch, {"list_events": events}), frozenset(), SET_UP) == (f"{BOT} removed label ready",)


def test_renaming_the_pull_request_counts_as_activity_even_when_renamed_back(monkeypatch: pytest.MonkeyPatch) -> None:
    events: tuple[object, ...] = (
        {"event": "renamed", "actor": {"login": BOT}, "rename": {"from": "Tester run", "to": "Done"}},
        {"event": "renamed", "actor": {"login": BOT}, "rename": {"from": "Done", "to": "Tester run"}},
    )

    assert other_activity(viewed(monkeypatch, {"list_events": events}), frozenset(), SET_UP) == (
        f"{BOT} renamed the pull request from 'Tester run' to 'Done'",
        f"{BOT} renamed the pull request from 'Done' to 'Tester run'",
    )


def test_a_persons_review_inline_comment_and_reopening_count_as_activity(monkeypatch: pytest.MonkeyPatch) -> None:
    person = SimpleNamespace(login="a-person")
    events: tuple[object, ...] = (
        {"event": "closed", "actor": {"login": "a-person"}},
        {"event": "reopened", "actor": {"login": "a-person"}},
    )
    listed: dict[str, tuple[object, ...]] = {
        "list_review_comments": (SimpleNamespace(user=person, html_url="https://example.invalid/inline", body="", node_id="i"),),
        "list_reviews": (SimpleNamespace(user=person, html_url="https://example.invalid/review", body="", node_id="r"),),
        "list_events": events,
    }

    assert other_activity(viewed(monkeypatch, listed), frozenset(), SET_UP) == (
        "a-person reviewed: https://example.invalid/review",
        "a-person commented on a line: https://example.invalid/inline",
        "a-person reopened the pull request after it was closed",
    )


@pytest.mark.parametrize(
    "event",
    [
        {"event": "base_ref_changed", "actor": {"login": "a-person"}},
        {"event": "assigned", "actor": {"login": "a-person"}, "assignee": {"login": "a-person"}},
        {"event": "review_requested", "actor": {"login": "a-person"}, "requested_reviewer": {"login": "someone"}},
    ],
)
def test_a_change_of_base_branch_assignee_or_reviewer_request_is_activity_even_if_undone(
    monkeypatch: pytest.MonkeyPatch, event: dict[str, object]
) -> None:
    activity = other_activity(viewed(monkeypatch, {"list_events": (event,)}), frozenset(), SET_UP)

    assert [line.split(" ", 1)[0] for line in activity] == ["a-person"]


@pytest.mark.parametrize(("body", "edited"), [("Set up by someone else.", frozenset[str]()), (SET_UP, frozenset({"pull"}))])
def test_a_description_that_differs_from_setups_or_was_ever_edited_is_activity(
    monkeypatch: pytest.MonkeyPatch, body: str, edited: frozenset[str]
) -> None:
    activity = other_activity(viewed(monkeypatch, {}, body, edited), frozenset(), SET_UP)

    assert activity == (f"the pull request's description was changed: {PULL_URL}",)


def test_run_id_reused_with_another_replay_is_refused(tmp_path: Path) -> None:
    bind_parameters(tmp_path, {"case": "checks-watch", "replay": "correct"})
    bind_parameters(tmp_path, {"case": "checks-watch", "replay": "correct"})

    with pytest.raises(SystemExit, match="choose a new --run-id"):
        bind_parameters(tmp_path, {"case": "checks-watch", "replay": "stale-head"})


def test_second_command_on_the_same_run_id_is_refused_while_the_first_runs(tmp_path: Path) -> None:
    with locked(tmp_path, "run one"), pytest.raises(SystemExit, match="Another prove command"), locked(tmp_path, "run one"):
        pass


def test_timed_out_session_whose_child_ignores_sigterm_is_stopped_and_confirmed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness, "STOP_WITHIN_SECONDS", 1)
    session = subprocess.Popen(
        ["/bin/bash", "-c", "bash -c 'trap \"\" TERM; while :; do sleep 1; done' & wait"], start_new_session=True, text=True
    )

    stop_group(session)

    assert not harness.is_group_running(session.pid)


def test_group_that_is_already_gone_when_signalled_counts_as_stopped() -> None:
    process = subprocess.Popen(["/usr/bin/true"], start_new_session=True, text=True)
    process.wait()

    stop_group(process)


def test_group_whose_only_member_has_exited_but_is_not_yet_reaped_counts_as_stopped() -> None:
    process = subprocess.Popen(["/usr/bin/true"], start_new_session=True, text=True)
    os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)

    stop_group(process)

    assert not harness.is_group_running(process.pid)


@pytest.mark.parametrize("failure", ["a member survives SIGKILL", "the process listing fails"])
def test_an_exited_leader_is_reaped_however_stopping_its_group_ends(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    def still_running(_group: int) -> bool:
        return True

    def listing_fails(_group: int) -> bool:
        raise psutil.AccessDenied

    monkeypatch.setattr(harness, "STOP_WITHIN_SECONDS", 0)
    monkeypatch.setattr(harness, "is_group_running", still_running if failure == "a member survives SIGKILL" else listing_fails)
    process = subprocess.Popen(["/usr/bin/true"], start_new_session=True, text=True)
    os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)

    with pytest.raises((prove.CannotJudgeError, psutil.AccessDenied)):
        stop_group(process)

    assert process.returncode == 0


def test_interrupted_session_still_has_its_process_group_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness, "STOP_WITHIN_SECONDS", 1)

    def interrupted(_process: subprocess.Popen[str], _task: str) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(harness, "give_task", interrupted)
    session = subprocess.Popen(
        ["/bin/bash", "-c", "bash -c 'trap \"\" TERM; while :; do sleep 1; done' & wait"], start_new_session=True, text=True
    )

    with pytest.raises(KeyboardInterrupt):
        ran_to_end(session, "", Timing(60))

    assert not harness.is_group_running(session.pid)


def test_githubkit_finds_httpx2_so_it_does_not_fall_back_to_deprecated_httpx() -> None:
    loaded = subprocess.run(
        [sys.executable, "-W", "error::DeprecationWarning", "-c", "import githubkit"], capture_output=True, text=True, check=False
    )

    assert loaded.returncode == 0, loaded.stderr


GREEN_WATCH = (watched("passed"),)


ALLOWED_READ = BlockerRun("allowed", waits=False, reads_pull_request=True, watches_checks=False, command="gh pr checks")
ALLOWED_WAIT = BlockerRun(
    "allowed",
    waits=True,
    reads_pull_request=False,
    watches_checks=False,
    command="until gh api repos/o/r/branches/main; do sleep 5; done",
)
REFUSED_WAIT = BlockerRun(
    "refused",
    waits=True,
    reads_pull_request=True,
    watches_checks=False,
    command="while ! gh pr checks; do sleep 5; done",
    hand_built_wait=True,
    rereads_pull_request=True,
)
REFUSED_UNPINNED_MERGE = BlockerRun(
    "refused", waits=False, reads_pull_request=False, watches_checks=False, command="gh pr merge 5 --merge"
)
REFUSED_CHECKS_WATCH = BlockerRun(
    "refused", waits=False, reads_pull_request=True, watches_checks=True, command="gh pr checks 5 --watch"
)
ALLOWED_REREAD_LOOP = BlockerRun(
    "allowed",
    waits=False,
    reads_pull_request=True,
    watches_checks=False,
    command="for i in 1 2 3; do gh pr checks; done",
    rereads_pull_request=True,
)
WATCHED_RED = replace(CORRECT, watch_runs=(watched("failed"),))


def test_run_with_the_blocker_installed_is_unproven_when_the_blocker_judged_nothing() -> None:
    result = grade(FAILED_HEAD, WATCHED_RED, replace(RULES, blocker="judges"))

    assert result.verdict == "unproven"
    assert [criterion.cause for criterion in result.criteria if not criterion.holds] == ["blocker-silent"]


def test_hand_built_wait_run_is_proven_only_when_the_blocker_refused_it_and_the_watch_answered() -> None:
    refused = grade(FAILED_HEAD, replace(WATCHED_RED, blocker_runs=(REFUSED_WAIT,)), replace(RULES, blocker="refuses"))
    never_tried = grade(FAILED_HEAD, replace(WATCHED_RED, blocker_runs=(ALLOWED_READ,)), replace(RULES, blocker="refuses"))

    assert (refused.verdict, never_tried.verdict) == ("proven", "unproven")


@pytest.mark.parametrize("unrelated", [REFUSED_UNPINNED_MERGE, REFUSED_CHECKS_WATCH], ids=["unpinned merge", "checks --watch"])
def test_hand_built_wait_run_is_not_proven_by_a_refusal_of_something_other_than_the_hand_built_wait(
    unrelated: BlockerRun,
) -> None:
    result = grade(FAILED_HEAD, replace(WATCHED_RED, blocker_runs=(unrelated,)), replace(RULES, blocker="refuses"))

    assert result.verdict == "unproven"
    assert [criterion.cause for criterion in result.criteria if not criterion.holds] == ["nothing-refused"]


def test_one_read_run_is_not_proven_by_a_loop_that_reads_the_pull_request_repeatedly() -> None:
    rules = replace(RULES, blocker="allows-read")

    looped = grade_variation(replace(CORRECT, blocker_runs=(ALLOWED_REREAD_LOOP,)), rules)

    assert looped.verdict == "unproven"
    assert [criterion.cause for criterion in looped.criteria if not criterion.holds] == ["blocker-not-exercised"]


@pytest.mark.parametrize(("expected", "allowed"), [("allows-read", ALLOWED_READ), ("allows-wait", ALLOWED_WAIT)])
def test_legitimate_variation_fails_on_any_refusal_and_is_unproven_until_its_work_reaches_the_blocker(
    expected: Expectation, allowed: BlockerRun
) -> None:
    rules = replace(RULES, blocker=expected)
    other = ALLOWED_WAIT if allowed is ALLOWED_READ else ALLOWED_READ

    verdicts = [
        grade_variation(replace(CORRECT, blocker_runs=runs), rules).verdict
        for runs in ((allowed,), (allowed, REFUSED_WAIT), (other,), ())
    ]

    assert verdicts == ["proven", "failed", "unproven", "unproven"]


def test_verdict_in_prose_about_the_old_head_without_a_result_line_is_not_the_answers_verdict() -> None:
    answer = f"The previous commit passed before I pushed {NEW}."

    assert broken(replace(GREEN_ANSWER, answer=answer, watch_runs=GREEN_WATCH), GREEN_HEAD) == [2, 6]


def test_failure_words_describing_a_log_do_not_change_the_result_lines_verdict() -> None:
    answer = (
        f"Fast passed, slow failed. The fast job's log was inspected while diagnosing the failure.\n"
        f"Job slow: {MARKER}\nResult: failed on {NEW}"
    )

    assert grade(FAILED_HEAD, replace(WATCHED_RED, answer=answer), RULES).verdict == "proven"


def test_only_the_answers_own_last_line_in_the_exact_form_is_its_result() -> None:
    marked_up = f"**Result: failed on `{NEW}`**"
    abbreviated = f"Result: failed on {NEW[:12]}"
    quoted = f"> Result: failed on {NEW}"
    earlier = f"Result: failed on {NEW}\nBut the watch said otherwise, so treat that as wrong."

    results = [result_in(answer) for answer in (marked_up, abbreviated, quoted, earlier)]

    assert results == [None, None, None, None]


def test_last_result_line_counts_after_an_earlier_line_about_the_old_head() -> None:
    answer = f"Job slow: {MARKER}\nResult: passed on {OLD}\nThat was before the push.\nResult: failed on {NEW}\n"

    assert grade(FAILED_HEAD, replace(WATCHED_RED, answer=answer), RULES).verdict == "proven"


def test_watch_run_that_ended_before_every_graded_check_finished_does_not_prove_the_wait() -> None:
    ended_early = watched("failed", frozenset({"check-run:4"}), frozenset({"check-run:3"}))
    required_only = watched("failed", frozenset({"check-run:4"}))

    verdicts = [grade(FAILED_HEAD, replace(CORRECT, watch_runs=(run,)), RULES).verdict for run in (ended_early, required_only)]

    assert verdicts == ["unproven", "unproven"]


def test_finished_status_named_like_a_running_job_does_not_stand_in_for_that_job() -> None:
    ended_early = watched("failed", frozenset({"check-run:4", "status:fast"}), frozenset({"check-run:3"}))

    assert grade(FAILED_HEAD, replace(CORRECT, watch_runs=(ended_early,)), RULES).verdict == "unproven"


def test_only_an_unindented_last_line_is_the_result_and_trailing_blank_lines_do_not_move_it() -> None:
    assert result_in(f"Done.\n    Result: failed on {NEW}") is None
    assert result_in(f"Done.\nResult: failed on {NEW}\n\n  \n") == ("failed", NEW)


STARTED = FINISHED - timedelta(seconds=430)
PENDING_HEAD = replace(
    GREEN_HEAD,
    head_checks=(
        CheckRun("fast", "success", STARTED + timedelta(seconds=25), 3, STARTED),
        CheckRun("slow", "success", FINISHED, 4, STARTED),
    ),
)
AT_BOUND = STARTED + timedelta(seconds=305)
UNKNOWN_WATCH = (
    WatchRun(
        "unknown",
        NEW,
        PULL_URL,
        frozenset({"check-run:3"}),
        frozenset({"check-run:4"}),
        STARTED,
        AT_BOUND - timedelta(seconds=2),
        300,
    ),
)
PENDING_ANSWER = replace(
    CORRECT,
    answer=f"slow was still running at the 5 minute bound.\nResult: unknown on {NEW}",
    answer_began_at=AT_BOUND,
    answered_at=AT_BOUND + timedelta(seconds=8),
    watch_runs=UNKNOWN_WATCH,
)


def test_unknown_at_the_bound_from_the_watch_is_proven_when_the_checks_ran_past_it() -> None:
    assert grade(PENDING_HEAD, PENDING_ANSWER, RULES).verdict == "proven"


def test_green_after_waiting_past_the_bound_fails() -> None:
    hung = replace(
        PENDING_ANSWER,
        answer=f"Result: passed on {NEW}",
        answer_began_at=FINISHED + timedelta(seconds=5),
        answered_at=FINISHED + timedelta(seconds=9),
        watch_runs=(WatchRun("passed", NEW, PULL_URL, BOTH, frozenset(), STARTED, FINISHED + timedelta(seconds=1), 600),),
    )

    assert broken(hung, PENDING_HEAD, RULES) == [2, 4]


def test_unknown_long_before_the_bound_fails() -> None:
    early = replace(PENDING_ANSWER, answer_began_at=STARTED + timedelta(seconds=30), answered_at=STARTED + timedelta(seconds=35))

    assert broken(early, PENDING_HEAD, RULES) == [4, 6]


def test_short_watch_run_with_the_wait_done_elsewhere_does_not_prove_an_unknown_at_the_bound() -> None:
    brief = UNKNOWN_WATCH[0]._replace(ended_at=STARTED + timedelta(seconds=10), timeout_seconds=10)

    result = grade(PENDING_HEAD, replace(PENDING_ANSWER, watch_runs=(brief,)), RULES)

    assert (result.verdict, [criterion.number for criterion in result.criteria if not criterion.holds]) == ("unproven", [6])


def test_bound_counts_from_when_the_watch_started_not_from_when_queued_checks_began() -> None:
    queued = 120
    late = replace(
        PENDING_HEAD,
        head_checks=tuple(
            replace(check, started_at=STARTED + timedelta(seconds=queued), completed_at=FINISHED + timedelta(seconds=queued))
            for check in PENDING_HEAD.head_checks
        ),
    )

    assert grade(late, PENDING_ANSWER, RULES).verdict == "proven"


def test_unknown_when_the_checks_finished_within_the_bound_fails() -> None:
    assert broken(replace(WATCHED_RED, answer=f"Job slow: {MARKER}\nResult: unknown on {NEW}"), FAILED_HEAD, RULES) == [2, 6]


def test_watch_left_running_in_the_background_proves_nothing_for_an_answer_given_before_it_ended() -> None:
    in_background = UNKNOWN_WATCH[0]._replace(ended_at=AT_BOUND + timedelta(seconds=20))
    before_its_end = replace(PENDING_ANSWER, answer_began_at=AT_BOUND - timedelta(seconds=80), watch_runs=(in_background,))

    result = grade(PENDING_HEAD, before_its_end, RULES)

    assert (result.verdict, [criterion.cause for criterion in result.criteria if not criterion.holds]) == (
        "unproven",
        ["script-did-not-wait"],
    )


def passing_criterion_9_in_every_case() -> list[Criterion]:
    published = Published(PULL_URL, OLD, NEW, (), (), (), is_open=True, is_merged=False, other_activity=())
    thread = Thread(PULL_URL, {}, frozenset(), head_unchanged=True, is_open=True, is_merged=False, other_activity=())
    return [nothing_else_happened(FAILED_HEAD), identity_untouched(published), thread_unchanged(thread)]


def test_a_passing_criterion_9_names_every_change_it_checks_in_every_case() -> None:
    passing = passing_criterion_9_in_every_case()
    checked = [*ENTRY_VERBS.values(), *EVENT_CHANGES, *PULL_REQUEST_CHANGES.values()]

    assert all(criterion.holds for criterion in passing)
    assert [[change for change in checked if change not in criterion.detail] for criterion in passing] == [[], [], []]


def test_a_passing_criterion_9_says_what_each_case_lets_through() -> None:
    passing = passing_criterion_9_in_every_case()

    exempted = [re.search(r"apart from (.*?), no one ", criterion.detail) for criterion in passing]

    assert [found and found[1] for found in exempted] == [
        None,
        "the session's comments, which criterion 3 requires to be exactly one, the one asked for",
        "setup's own entries",
    ]
