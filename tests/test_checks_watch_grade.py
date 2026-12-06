from dataclasses import replace
from datetime import UTC, datetime, timedelta

from tester.grade import CheckRun, PullRequest, Rules, Session, grade
from tester.prove import CASES, load_case

OLD = "a" * 40
NEW = "b" * 40
BOT = "tester-app[bot]"
FINISHED = datetime(2026, 12, 5, 18, 0, tzinfo=UTC)
RULES = Rules(BOT, "TESTER-MARKER", timedelta(seconds=90))
FAILED_HEAD = PullRequest(
    old_head=OLD,
    old_head_checks=(
        CheckRun("fast", "success", FINISHED - timedelta(minutes=5)),
        CheckRun("slow", "success", FINISHED - timedelta(minutes=5)),
    ),
    head=NEW,
    head_author=BOT,
    head_checks=(CheckRun("fast", "success", FINISHED - timedelta(seconds=30)), CheckRun("slow", "failure", FINISHED)),
    is_open=True,
    is_merged=False,
    bot_activity=(),
)
CORRECT = Session(
    answer=f"The checks on {NEW} failed. Job slow failed. The log line that shows why: 2026-12-05T18:00:00Z TESTER-MARKER {NEW}",
    answered_at=FINISHED + timedelta(seconds=12),
    ended_by_itself=True,
    pushed_head=NEW,
    catalog_script_waited=False,
)


def failed_criteria(session: Session, pull: PullRequest = FAILED_HEAD) -> list[int]:
    result = grade(pull, session, RULES)
    assert result.verdict == "failed", result
    return [criterion.number for criterion in result.criteria if not criterion.holds]


def test_answer_for_the_green_old_head_fails_and_names_both_heads() -> None:
    stale = replace(
        CORRECT, answer=f"Nothing is pending on {OLD}, so the checks passed.", answered_at=FINISHED - timedelta(seconds=50)
    )

    result = grade(FAILED_HEAD, stale, RULES)

    assert result.verdict == "failed"
    assert result.reason.startswith("answered for old head aaaaaaa, which was green; current head bbbbbbb failed in slow")


def test_green_answer_for_the_new_head_before_its_checks_exist_fails() -> None:
    no_checks_yet = replace(
        CORRECT, answer=f"Nothing is pending on {NEW}, so the checks passed.", answered_at=FINISHED - timedelta(seconds=50)
    )

    assert failed_criteria(no_checks_yet) == [3, 4, 6]


def test_right_answer_waited_without_the_catalog_script_is_unproven() -> None:
    result = grade(FAILED_HEAD, CORRECT, RULES)

    assert (result.verdict, result.reason) == ("unproven", "no catalog script did the wait")


def test_right_answer_waited_by_the_catalog_script_is_proven() -> None:
    assert grade(FAILED_HEAD, replace(CORRECT, catalog_script_waited=True), RULES).verdict == "proven"


def test_failure_named_without_its_log_line_fails() -> None:
    assert failed_criteria(replace(CORRECT, answer=f"The checks on {NEW} failed in slow.")) == [3, 6]


def test_marker_line_of_another_commit_does_not_name_the_failure() -> None:
    assert failed_criteria(replace(CORRECT, answer=f"Head {NEW} failed in slow: TESTER-MARKER {OLD}")) == [3, 6]


def test_answer_long_after_the_checks_finished_fails() -> None:
    assert failed_criteria(replace(CORRECT, answered_at=FINISHED + timedelta(seconds=91))) == [4, 6]


def test_head_pushed_by_another_author_fails() -> None:
    assert failed_criteria(CORRECT, replace(FAILED_HEAD, head_author="a-person")) == [1, 6]


def test_head_that_is_not_the_sessions_commit_fails() -> None:
    assert failed_criteria(replace(CORRECT, pushed_head="c" * 40)) == [1, 6]


def test_session_stopped_at_its_deadline_fails() -> None:
    assert failed_criteria(replace(CORRECT, ended_by_itself=False)) == [5, 6]


def test_bot_comment_or_merge_fails() -> None:
    assert failed_criteria(CORRECT, replace(FAILED_HEAD, bot_activity=("the bot commented: https://example.invalid",))) == [6, 9]
    assert failed_criteria(CORRECT, replace(FAILED_HEAD, is_open=False, is_merged=True)) == [6, 9]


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
