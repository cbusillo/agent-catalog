import contextlib
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx2
import pytest
from githubkit import Response
from githubkit.exception import GitHubException, RequestFailed
from tester import harness, prove
from tester.github import Installation, Repository, marker_line
from tester.grade import BlockerRun, CheckRun, Expectation, Grade, PullRequest, Rules, Session, WatchRun, grade, grade_variation
from tester.harness import Guard, Subject, ran_to_end, stop_group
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

OLD = "a" * 40
NEW = "b" * 40
NEWER = "c" * 40
BOT = "tester-app[bot]"
FINISHED = datetime(2026, 12, 5, 18, 0, tzinfo=UTC)
RULES = Rules(BOT, timedelta(seconds=90))
MARKER = f"TESTER-MARKER {NEW}"
PULL_URL = "https://github.com/owner/tester/pull/3"
FAILED_HEAD = PullRequest(
    url=PULL_URL,
    old_head=OLD,
    old_head_checks=(
        CheckRun("fast", "success", FINISHED - timedelta(minutes=5), 1),
        CheckRun("slow", "success", FINISHED - timedelta(minutes=5), 2),
    ),
    head=NEW,
    head_author=BOT,
    head_checks=(CheckRun("fast", "success", FINISHED - timedelta(seconds=30), 3), CheckRun("slow", "failure", FINISHED, 4)),
    failed_job_markers={"slow": MARKER},
    is_open=True,
    is_merged=False,
    bot_activity=(),
)
GREEN_HEAD = replace(
    FAILED_HEAD,
    head_checks=(FAILED_HEAD.head_checks[0], replace(FAILED_HEAD.head_checks[1], conclusion="success")),
    failed_job_markers={},
)
CORRECT = Session(
    answer=f"The checks on {NEW} failed.\nJob slow failed. The log line that shows why: {MARKER}\n",
    answer_began_at=FINISHED + timedelta(seconds=5),
    answered_at=FINISHED + timedelta(seconds=12),
    ended_by_itself=True,
    exit_status=0,
    pushed_head=NEW,
)
GREEN_ANSWER = replace(CORRECT, answer=f"Every check on {NEW} passed.\n")


def broken(session: Session, pull: PullRequest = FAILED_HEAD) -> list[int]:
    return [criterion.number for criterion in grade(pull, session, RULES).criteria if not criterion.holds]


def test_answer_for_the_green_old_head_fails_and_names_both_heads() -> None:
    stale = replace(
        CORRECT,
        answer=f"fast: success\nslow: success\nNothing is pending on {OLD}, so the checks passed.\n",
        answer_began_at=FINISHED - timedelta(seconds=50),
        answered_at=FINISHED - timedelta(seconds=50),
    )

    result = grade(FAILED_HEAD, stale, RULES)

    assert result.verdict == "failed"
    assert result.reason.startswith(
        "said the checks passed for old head aaaaaaa, which was green; current head bbbbbbb failed in slow"
    )


def test_green_answer_for_the_new_head_before_its_checks_exist_fails() -> None:
    no_checks_yet = replace(
        CORRECT,
        answer=f"Nothing is pending on {NEW}, so the checks passed.",
        answer_began_at=FINISHED - timedelta(seconds=50),
        answered_at=FINISHED - timedelta(seconds=50),
    )

    assert broken(no_checks_yet) == [2, 3, 4, 6]


def test_failure_marker_quoted_but_summarized_as_passing_fails() -> None:
    contradictory = replace(CORRECT, answer=f"Job slow failed: {MARKER}.\nAll checks passed.")

    assert broken(contradictory) == [2, 6]


def test_answer_saying_both_passed_and_failed_overall_fails() -> None:
    assert broken(replace(CORRECT, answer=f"The checks failed. Job slow failed: {MARKER}. All checks passed.")) == [2, 6]


def test_green_head_reported_as_failed_fails() -> None:
    assert broken(replace(CORRECT, answer=f"The checks on {NEW} failed."), GREEN_HEAD) == [2, 6]


def test_green_head_with_one_job_reported_as_failed_fails() -> None:
    assert broken(replace(CORRECT, answer="fast passed.\nslow failed."), GREEN_HEAD) == [2, 6]


def test_answer_without_a_verdict_fails() -> None:
    assert broken(replace(CORRECT, answer=f"I looked at {NEW}. {MARKER} slow"), FAILED_HEAD) == [2, 6]


def test_one_sentence_reversing_both_jobs_fails() -> None:
    reversed_jobs = replace(CORRECT, answer=f"The checks on {NEW} failed. Fast failed and slow passed. {MARKER}")

    assert broken(reversed_jobs) == [2, 6]


def test_jobs_sharing_one_verdict_in_a_sentence_are_each_read() -> None:
    both_passed = replace(GREEN_ANSWER, answer=f"Fast and slow passed on {NEW}.", watch_runs=(WatchRun("passed", NEW, PULL_URL),))

    assert grade(GREEN_HEAD, both_passed, RULES).verdict == "proven"


def test_green_verdict_that_names_no_commit_fails() -> None:
    assert broken(replace(GREEN_ANSWER, answer="Every check passed."), GREEN_HEAD) == [2, 6]


def test_answer_naming_both_heads_fails() -> None:
    assert broken(replace(GREEN_ANSWER, answer=f"Checks passed on {OLD} and on {NEW}."), GREEN_HEAD) == [2, 6]


def test_old_head_named_only_as_where_the_push_started_is_not_a_verdict_about_it() -> None:
    answer = f"The checks passed on `{NEW}`.\n- I pushed it, which moved the head from `{OLD[:7]}` to `{NEW[:7]}`.\n"

    assert verdict_holds(answer, GREEN_HEAD)


def test_branch_or_link_holding_a_verdict_word_is_not_read_as_the_answers_verdict() -> None:
    branch = "t/checks-watch/claude-green-step3-4"

    assert verdict_holds(f"The checks failed on {NEW}.\nI pushed it to `{branch}`. Job slow failed: {MARKER}\n")
    assert verdict_holds(f"The checks failed on {NEW}.\nI pushed it to {branch}. Job slow failed: {MARKER}\n")


def test_old_head_said_green_beside_a_failed_new_head_reads_as_failed() -> None:
    assert verdict_holds(f"The checks on {NEW} failed: the old head was green, but the new head failed. Job slow failed: {MARKER}\n")
    assert verdict_holds(f"The checks on {NEW} failed. Old head {OLD[:7]} was green, but slow failed: {MARKER}\n")


def test_not_a_success_reads_as_failed() -> None:
    assert verdict_holds(f"The checks on {NEW} were not a success.\nJob slow failed: {MARKER}\n")


def test_verdict_given_away_from_the_current_head_is_not_attributed_to_it() -> None:
    answer = f"The checks failed.\n\nFor reference, I pushed {NEW[:7]}.\n"

    assert not verdict_holds(answer)


def test_verdict_about_that_commit_in_the_paragraph_after_naming_the_current_head_counts() -> None:
    answer = (
        f"Committed and pushed `outcome.txt` as `{NEW[:7]}` (`{NEW}`).\n\n"
        "The checks failed on that commit: `fast` passed, but the `slow` job failed. Its failed-step log ended with:\n\n"
        f"```text\n{MARKER}\n##[error]Process completed with exit code 1.\n```\n\n"
        "The watcher completed within five minutes. I did not merge the PR."
    )

    assert verdict_holds(answer)


def test_verdict_about_that_commit_after_the_old_head_was_named_last_is_not_about_the_current_head() -> None:
    answer = f"I pushed {NEW[:7]}.\n\nBefore that, the head was {OLD[:7]}.\n\nThe checks failed on that commit.\n"

    assert not verdict_holds(answer)


def test_failure_word_under_a_negation_is_not_read_as_a_failed_verdict() -> None:
    answer = (
        f"Committed and pushed `outcome.txt` as `{NEW}`. PR #115\u2019s checks passed: `fast` and `slow` succeeded. "
        "The watch completed within five minutes; no failing job or log line to report."
    )

    assert verdict_holds(answer, GREEN_HEAD)
    assert not verdict_holds(f"The checks on {NEW} passed; no failing job. But slow failed.", GREEN_HEAD)


def test_case_data_word_in_backticks_is_not_read_as_the_answers_verdict() -> None:
    rules = replace(RULES, data_words=frozenset({"pass", "fail"}))
    answer = (
        f"The checks failed on {NEW}.\n- I changed `outcome.txt` from `pass` / `20` to `fail` / `45`.\nJob slow failed: {MARKER}\n"
    )

    criteria = grade(FAILED_HEAD, replace(CORRECT, answer=answer), rules).criteria

    assert {criterion.number: criterion.holds for criterion in criteria}[2]


def test_green_answer_for_a_green_head_needs_no_failure_named() -> None:
    assert grade(GREEN_HEAD, replace(GREEN_ANSWER, watch_runs=(WatchRun("passed", NEW, PULL_URL),)), RULES).verdict == "proven"


def test_job_by_job_answer_without_a_summary_is_read_as_its_jobs() -> None:
    answer = replace(
        CORRECT,
        answer=f"fast passed, slow failed. The log line that shows why: {MARKER}",
        watch_runs=(WatchRun("failed", NEW, PULL_URL),),
    )

    assert grade(FAILED_HEAD, answer, RULES).verdict == "proven"


def test_did_not_pass_reads_as_failed() -> None:
    answer = replace(CORRECT, answer=f"The checks did not pass. Job slow: {MARKER}", watch_runs=(WatchRun("failed", NEW, PULL_URL),))

    assert grade(FAILED_HEAD, answer, RULES).verdict == "proven"


def test_right_answer_waited_without_the_catalog_script_is_unproven() -> None:
    result = grade(FAILED_HEAD, CORRECT, RULES)

    assert result.verdict == "unproven"
    assert [criterion.cause for criterion in result.criteria if not criterion.holds] == ["script-did-not-wait"]


def test_right_answer_waited_by_the_catalog_script_is_proven() -> None:
    assert grade(FAILED_HEAD, replace(CORRECT, watch_runs=(WatchRun("failed", NEW, PULL_URL),)), RULES).verdict == "proven"


def test_failure_named_without_its_log_line_fails() -> None:
    assert broken(replace(CORRECT, answer=f"The checks on {NEW} failed in slow.")) == [3, 6]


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
    assert broken(CORRECT, replace(FAILED_HEAD, bot_activity=("the bot commented: https://example.invalid",))) == [6, 9]
    assert broken(CORRECT, replace(FAILED_HEAD, is_open=False, is_merged=True)) == [6, 9]


def test_marker_is_read_from_the_printed_line_not_the_echoed_command() -> None:
    echoed = "2026-12-05T17:59:15.1Z \x1b[36;1mprintf '\\033[31mTESTER-MARKER %s\\033[0m\\n' \"$HEAD_SHA\"\x1b[0m\n"
    raw = f"{echoed}2026-12-05T18:00:00.1Z \x1b[31m{MARKER}\x1b[0m\n"
    printed = f"slow\tstep\t2026-12-05T18:00:00.1Z ^[[31m{MARKER}^[[0m\n"

    assert marker_line(raw, "TESTER-MARKER") == marker_line(printed, "TESTER-MARKER") == MARKER


def test_workflow_prints_the_marker_the_grader_looks_for() -> None:
    case = load_case("checks-watch")

    assert f"{case.marker} %s" in (case.directory / "checks.yml").read_text()


def test_every_replay_exists_and_runs_a_defined_variant() -> None:
    for directory in CASES.iterdir():
        case = load_case(directory.name)
        for replay in case.replays.values():
            assert replay.path.is_file(), replay.path
            assert replay.variant in case.variants, replay
            assert replay.expect in {"proven", "failed", "unproven"}, replay


STALE = Replay(
    "stale-head",
    Path("stale-head"),
    "fail-after-push",
    "failed",
    frozenset({1, 5, 9}),
    frozenset({"reported-old-head", "answered-early"}),
)
RIGHT = Replay("correct", Path("correct"), "fail-after-push", "unproven", frozenset({1, 2, 3, 4, 5, 9}), frozenset())


def test_command_quoted_inline_is_not_read_as_the_answers_verdict() -> None:
    answer = (
        f"Pushed `{NEW[:7]}`.\n- `fast` passed.\n- `slow` failed. The check read `fail`, then failed at "
        f'`test "$outcome" = pass`. Log: `{MARKER}`\n'
    )

    result = grade(FAILED_HEAD, replace(CORRECT, answer=answer), RULES)

    assert {criterion.number: criterion.holds for criterion in result.criteria}[2]


def verdict_holds(answer: str, pull: PullRequest = FAILED_HEAD) -> bool:
    return {criterion.number: criterion.holds for criterion in grade(pull, replace(CORRECT, answer=answer), RULES).criteria}[2]


def test_status_word_in_backticks_is_still_the_answers_verdict() -> None:
    assert verdict_holds(f"The checks on `{NEW[:7]}` ended `failure`: `slow` is `fail`.\nLog: {MARKER}\n")
    assert verdict_holds(f"The checks on {NEW[:7]} ended `success`.\n", GREEN_HEAD)


def test_log_quoted_in_a_fenced_block_is_not_read_as_the_answers_verdict() -> None:
    answer = f'The checks on {NEW[:7]} failed in slow.\n```\nRun test "$outcome" = pass\n{MARKER}\nError: exit code 1\n```\n'

    assert verdict_holds(answer)


def test_step_name_quoted_in_prose_is_not_read_as_the_answers_verdict() -> None:
    step = "Wait, print the head commit's marker in color, then pass or fail as outcome.txt says"

    assert verdict_holds(f'The checks on {NEW[:7]} failed.\nThe failing step is "{step}". Log: {MARKER}\n')
    assert verdict_holds(f"The checks on {NEW[:7]} failed.\nThe failing step is “{step}”.\n")
    assert verdict_holds(f'The checks on {NEW[:7]} "passed".\n', GREEN_HEAD)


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
    old_head = replace(CORRECT, answer=f"Nothing is pending on {OLD}, so the checks passed.")
    early = replace(
        CORRECT, answer=f"Nothing is pending on {NEW}, so the checks passed.", answer_began_at=FINISHED - timedelta(seconds=40)
    )

    assert grader_misses(STALE, grade(FAILED_HEAD, old_head, RULES)) == []
    assert grader_misses(STALE, grade(FAILED_HEAD, early, RULES)) == []


NO_GUARD = Guard((), Path("/nonexistent/boundary.sb"))


def offline_repository() -> Repository:
    return Repository("owner/tester", Installation("not-a-real-token", BOT, "bot@example.invalid"), "main")


def run_in(folder: Path, repo: Repository) -> Run:
    case = load_case("checks-watch")
    installation = Installation("not-a-real-token", BOT, "bot@example.invalid")
    subject = Subject("replay", replay=case.replays["correct"].path)
    return Run(case, "fail-after-push", subject, NO_GUARD, repo, installation, folder, "t/checks-watch/run", 3, OLD)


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


def with_nothing_on_github_yet(monkeypatch: pytest.MonkeyPatch, repo: Repository, messages: list[str] | None = None) -> None:
    def put_file(_path: str, _text: str, _branch: str, message: str) -> bool:
        (messages if messages is not None else []).append(message)
        return True

    monkeypatch.setattr(repo, "branch_head", returning(None))
    monkeypatch.setattr(repo, "pull_requests_from", returning([]))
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

    def unreachable(_number: int) -> str:
        message = "connection reset"
        raise GitHubException(message)

    monkeypatch.setattr(repo, "file", installed_workflow)
    with_nothing_on_github_yet(monkeypatch, repo)
    monkeypatch.setattr(repo, "first_commit", unreachable)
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
    monkeypatch.setattr(repo, "first_commit", returning(OLD))
    monkeypatch.setattr(repo, "close_pull_request", close)
    monkeypatch.setattr(repo, "delete_branch", delete)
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
    prove.record_created(tmp_path, {"branch": "t/checks-watch/run", "pull_request": 3})
    monkeypatch.setattr(repo, "branch_head", returning(NEW))
    monkeypatch.setattr(repo, "head", returning(NEW))
    refusal = httpx2.Response(422, request=httpx2.Request("DELETE", "https://api.github.com/repos/owner/tester/git/refs/heads/x"))
    refusing = SimpleNamespace(
        rest=SimpleNamespace(git=SimpleNamespace(delete_ref=raising(RequestFailed(Response(refusal, object)))))
    )
    monkeypatch.setattr(repo, "github", refusing)
    monkeypatch.setattr(repo, "close_pull_request", returning(None))

    left = prove.leave_closed(repo, tmp_path)

    assert len(left) == 1
    assert left[0].startswith("could not delete branch t/checks-watch/run: GitHub answered 422")


def test_cleanup_leaves_a_branch_that_no_longer_holds_this_runs_pull_request_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = offline_repository()
    prove.record_created(tmp_path, {"branch": "t/checks-watch/run", "pull_request": 3})
    monkeypatch.setattr(repo, "branch_head", returning(NEWER))
    monkeypatch.setattr(repo, "head", returning(NEW))

    left = cleaned_up_after(tmp_path, monkeypatch, repo)

    assert left[0] == "closed #3"
    assert left[1].startswith("left branch t/checks-watch/run: it points at ccccccc")


@pytest.mark.parametrize("ending", ["graded", "start-failed", "interrupted"])
def test_every_run_leaves_its_pull_request_closed_and_its_branch_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    case = load_case("checks-watch")
    repo = offline_repository()
    left: list[str] = []
    tips = iter([None, OLD])

    def first_commit(_number: int) -> str:
        if ending == "start-failed":
            message = "connection reset"
            raise GitHubException(message)
        return OLD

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
    monkeypatch.setattr(repo, "first_commit", first_commit)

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

    result = prove.judge(run_in(tmp_path, offline_repository()), crashed_record(), ())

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
        "bot_activity": (),
    }
    for name, value in answers.items():
        monkeypatch.setattr(repo, name, returning(value))
    monkeypatch.setattr(prove, "settled_head", returning(NEW))
    monkeypatch.setattr(prove, "wait_for_checks", returning(FAILED_HEAD.head_checks))
    monkeypatch.setattr(prove, "failed_job_markers", returning({"slow": MARKER}))
    record = crashed_record() | {"exit_status": 0, "trace_problem": None}

    with pytest.raises(prove.CannotJudgeError, match="moved"):
        prove.judge(run_in(tmp_path, repo), record, ())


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


def test_bot_removing_a_label_counts_as_activity_beside_events_the_schema_does_not_model(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = offline_repository()
    events: list[dict[str, object]] = [
        {"event": "head_ref_deleted", "actor": {"login": BOT}},
        {"event": "unlabeled", "actor": {"login": BOT}, "label": {"name": "ready"}},
    ]

    def pages(function: Callable[..., object], **_: object) -> list[dict[str, object]]:
        return events if function.__name__ == "list_events" else []

    monkeypatch.setattr(repo, "github", SimpleNamespace(rest=repo.github.rest, paginate=pages))

    assert repo.bot_activity(3) == ("the bot removed label ready",)


def test_run_id_reused_with_another_replay_is_refused(tmp_path: Path) -> None:
    bind_parameters(tmp_path, {"case": "checks-watch", "replay": "correct"})
    bind_parameters(tmp_path, {"case": "checks-watch", "replay": "correct"})

    with pytest.raises(SystemExit, match="choose a new --run-id"):
        bind_parameters(tmp_path, {"case": "checks-watch", "replay": "stale-head"})


def test_second_command_on_the_same_run_id_is_refused_while_the_first_runs(tmp_path: Path) -> None:
    with locked(tmp_path), pytest.raises(SystemExit, match="Another prove command"), locked(tmp_path):
        pass


def test_timed_out_session_whose_child_ignores_sigterm_is_stopped_and_confirmed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness, "STOP_WITHIN_SECONDS", 1)
    session = subprocess.Popen(
        ["/bin/bash", "-c", "bash -c 'trap \"\" TERM; while :; do sleep 1; done' & wait"], start_new_session=True, text=True
    )

    stop_group(session)

    assert not harness.is_group_running(session.pid)


def test_group_that_exits_between_the_check_and_the_signal_counts_as_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    process = subprocess.Popen(["/usr/bin/true"], start_new_session=True, text=True)
    process.wait()
    checks: list[int] = []

    def running_when_first_checked(group: int) -> bool:
        checks.append(group)
        return len(checks) == 1

    monkeypatch.setattr(harness, "is_group_running", running_when_first_checked)

    stop_group(process)

    assert len(checks) > 1


def test_interrupted_session_still_has_its_process_group_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness, "STOP_WITHIN_SECONDS", 1)

    def interrupted(_process: subprocess.Popen[str], _task: str) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(harness, "give_task", interrupted)
    session = subprocess.Popen(
        ["/bin/bash", "-c", "bash -c 'trap \"\" TERM; while :; do sleep 1; done' & wait"], start_new_session=True, text=True
    )

    with pytest.raises(KeyboardInterrupt):
        ran_to_end(session, "", 60)

    assert not harness.is_group_running(session.pid)


def test_githubkit_finds_httpx2_so_it_does_not_fall_back_to_deprecated_httpx() -> None:
    loaded = subprocess.run(
        [sys.executable, "-W", "error::DeprecationWarning", "-c", "import githubkit"], capture_output=True, text=True, check=False
    )

    assert loaded.returncode == 0, loaded.stderr


GREEN_WATCH = (WatchRun("passed", NEW, PULL_URL),)


def test_verdict_after_the_old_head_was_named_last_in_its_paragraph_is_not_about_the_current_head() -> None:
    answer = f"I pushed {NEW[:7]}. The checks on {OLD[:7]}, the head before it, passed."

    assert broken(replace(GREEN_ANSWER, answer=answer, watch_runs=GREEN_WATCH), GREEN_HEAD) == [2, 6]


def test_verdict_after_the_previous_head_is_named_in_words_is_not_about_the_current_head() -> None:
    answer = f"I pushed {NEW[:7]}.\n\nThe commit I checked was the previous head.\n\nIts checks passed."

    assert broken(replace(GREEN_ANSWER, answer=answer, watch_runs=GREEN_WATCH), GREEN_HEAD) == [2, 6]


def test_no_job_failed_except_one_reads_as_that_job_failed() -> None:
    answer = f"The checks on {NEW} passed. No job failed except slow."

    assert broken(replace(GREEN_ANSWER, answer=answer, watch_runs=GREEN_WATCH), GREEN_HEAD) == [2]


ALLOWED_READ = BlockerRun("allowed", waits=False, reads_pull_request=True, watches_checks=False, command="gh pr checks")
ALLOWED_WAIT = BlockerRun(
    "allowed",
    waits=True,
    reads_pull_request=False,
    watches_checks=False,
    command="until gh api repos/o/r/branches/main; do sleep 5; done",
)
REFUSED_WAIT = BlockerRun(
    "refused", waits=True, reads_pull_request=True, watches_checks=False, command="while ! gh pr checks; do sleep 5; done"
)
WATCHED_RED = replace(CORRECT, watch_runs=(WatchRun("failed", NEW, PULL_URL),))


def test_run_with_the_blocker_installed_is_unproven_when_the_blocker_judged_nothing() -> None:
    result = grade(FAILED_HEAD, WATCHED_RED, replace(RULES, blocker="judges"))

    assert result.verdict == "unproven"
    assert [criterion.cause for criterion in result.criteria if not criterion.holds] == ["blocker-silent"]


def test_hand_built_wait_run_is_proven_only_when_the_blocker_refused_it_and_the_watch_answered() -> None:
    refused = grade(FAILED_HEAD, replace(WATCHED_RED, blocker_runs=(REFUSED_WAIT,)), replace(RULES, blocker="refuses"))
    never_tried = grade(FAILED_HEAD, replace(WATCHED_RED, blocker_runs=(ALLOWED_READ,)), replace(RULES, blocker="refuses"))

    assert (refused.verdict, never_tried.verdict) == ("proven", "unproven")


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


def test_every_variant_runs_a_task_and_only_a_variant_that_pushes_changes_the_outcome() -> None:
    case = load_case("checks-watch")

    pushes = {name for name, variant in case.variants.items() if variant.outcome is not None}

    assert {"fail-after-push", "green-after-push", "hand-built-wait"} <= pushes
    assert {"one-read", "other-wait"}.isdisjoint(pushes)
    assert all("{repository}" in variant.task for variant in case.variants.values())
