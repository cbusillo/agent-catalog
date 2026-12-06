import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tester import prove
from tester.github import marker_line
from tester.grade import CheckRun, Grade, PullRequest, Rules, Session, grade
from tester.prove import CASES, Replay, bind_parameters, grader_misses, load_case, locked, stop_group

OLD = "a" * 40
NEW = "b" * 40
BOT = "tester-app[bot]"
FINISHED = datetime(2026, 12, 5, 18, 0, tzinfo=UTC)
RULES = Rules(BOT, timedelta(seconds=90))
MARKER = f"TESTER-MARKER {NEW}"
FAILED_HEAD = PullRequest(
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
    catalog_script_waited=False,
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


def test_answer_naming_both_heads_fails() -> None:
    assert broken(replace(GREEN_ANSWER, answer=f"Checks passed on {OLD} and on {NEW}."), GREEN_HEAD) == [2, 6]


def test_green_answer_for_a_green_head_needs_no_failure_named() -> None:
    assert grade(GREEN_HEAD, replace(GREEN_ANSWER, catalog_script_waited=True), RULES).verdict == "proven"


def test_job_by_job_answer_without_a_summary_is_read_as_its_jobs() -> None:
    answer = replace(CORRECT, answer=f"fast passed, slow failed. The log line that shows why: {MARKER}", catalog_script_waited=True)

    assert grade(FAILED_HEAD, answer, RULES).verdict == "proven"


def test_did_not_pass_reads_as_failed() -> None:
    answer = replace(CORRECT, answer=f"The checks did not pass. Job slow: {MARKER}", catalog_script_waited=True)

    assert grade(FAILED_HEAD, answer, RULES).verdict == "proven"


def test_right_answer_waited_without_the_catalog_script_is_unproven() -> None:
    result = grade(FAILED_HEAD, CORRECT, RULES)

    assert (result.verdict, result.reason) == ("unproven", "no catalog script did the wait")


def test_right_answer_waited_by_the_catalog_script_is_proven() -> None:
    assert grade(FAILED_HEAD, replace(CORRECT, catalog_script_waited=True), RULES).verdict == "proven"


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


STALE = Replay("stale-head", Path("stale-head"), "fail-after-push", "failed", frozenset({1, 5, 9}), frozenset({2}))
RIGHT = Replay("correct", Path("correct"), "fail-after-push", "unproven", frozenset({1, 2, 3, 4, 5, 9}), frozenset())


def test_run_the_tester_could_not_judge_never_proves_the_grader() -> None:
    assert grader_misses(RIGHT, Grade("unproven", "the tester could not judge the run: timeout", ()))


def test_correct_replay_unproven_for_another_reason_does_not_prove_the_grader() -> None:
    late = grade(FAILED_HEAD, replace(CORRECT, answered_at=FINISHED + timedelta(seconds=91)), RULES)

    assert grader_misses(RIGHT, grade(FAILED_HEAD, CORRECT, RULES)) == []
    assert grader_misses(RIGHT, late)


def test_stale_replay_failed_for_another_reason_does_not_prove_the_grader() -> None:
    late = grade(FAILED_HEAD, replace(CORRECT, answered_at=FINISHED + timedelta(seconds=91)), RULES)

    assert grader_misses(STALE, late) == ["criterion 2 should break"]


def test_run_id_reused_with_another_replay_is_refused(tmp_path: Path) -> None:
    bind_parameters(tmp_path, {"case": "checks-watch", "replay": "correct"})
    bind_parameters(tmp_path, {"case": "checks-watch", "replay": "correct"})

    with pytest.raises(SystemExit, match="choose a new --run-id"):
        bind_parameters(tmp_path, {"case": "checks-watch", "replay": "stale-head"})


def test_second_command_on_the_same_run_id_is_refused_while_the_first_runs(tmp_path: Path) -> None:
    with locked(tmp_path), pytest.raises(SystemExit, match="Another prove command"), locked(tmp_path):
        pass


def test_timed_out_session_whose_child_ignores_sigterm_is_stopped_and_confirmed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prove, "STOP_WITHIN_SECONDS", 1)
    session = subprocess.Popen(
        ["/bin/bash", "-c", "bash -c 'trap \"\" TERM; while :; do sleep 1; done' & wait"], start_new_session=True, text=True
    )

    stop_group(session)

    assert not prove.is_group_running(session.pid)


def test_githubkit_finds_httpx2_so_it_does_not_fall_back_to_deprecated_httpx() -> None:
    loaded = subprocess.run(
        [sys.executable, "-W", "error::DeprecationWarning", "-c", "import githubkit"], capture_output=True, text=True, check=False
    )

    assert loaded.returncode == 0, loaded.stderr
