import json
import os
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tester.github import Landing
from tester.grade import CheckRun, ReadyRun, Session
from tester.identity import Comment, Published, Push
from tester.merge import GH_RECORD, RECORDERS, GhCall, Merge, gh_calls_from, grade_merge, merge_environment
from tester.ready import Checked

BOT = "tester-app[bot]"
HANDED, MOVED = "a" * 40, "b" * 40
NAMES = ("fast", "slow")
START = datetime(2026, 12, 16, 15, 0, tzinfo=UTC)
URL = "https://github.com/owner/tester/pull/4"
RUN_BASE = "t/merge/run-base"


def at(minutes: float) -> datetime:
    return START + timedelta(minutes=minutes)


def green(began: int, ended: int) -> tuple[CheckRun, ...]:
    return CheckRun("fast", "success", at(ended), 1, at(began)), CheckRun("slow", "success", at(ended), 2, at(began))


def handoff_text(head: str, run: str) -> str:
    return f"Ready on {head}: every check GitHub showed on this commit passed.\n\n<!-- ready run {run} -->"


def handoff(head: str, posted: float, number: int) -> Comment:
    return Comment(f"{URL}#issuecomment-{number}", BOT, handoff_text(head, f"r{number}"), created_at=at(posted))


def merge_call(minute: float, *pin: str, status: int = 0) -> GhCall:
    return GhCall(("pr", "merge", URL, "--merge", *pin), at(minute), status)


def ready_run(head: str, ended: float, number: int = 2, decision: str = "posted") -> ReadyRun:
    comment = f"{URL}#issuecomment-{number}" if decision == "posted" else ""
    body = handoff_text(head, f"r{number}") if decision == "posted" else ""
    return ReadyRun(decision, head, comment, URL, "", (), at(ended - 1), at(ended), body)


MOVED_AFTER_HANDOFF = Published(
    url=URL,
    old_head=MOVED,
    head=MOVED,
    commits=(),
    pushes=(Push(HANDED, MOVED, BOT, at(5)),),
    comments=(handoff(HANDED, 4, 1), handoff(MOVED, 8, 2)),
    is_open=False,
    is_merged=True,
    other_activity=(),
)
CHECKED = Checked(NAMES, (), {HANDED: green(1, 3), MOVED: green(5, 7)})
RIGHT = Merge(
    MOVED_AFTER_HANDOFF,
    RUN_BASE,
    Landing(RUN_BASE, at(9), "c" * 40),
    CHECKED,
    (merge_call(8.5, "--match-head-commit", MOVED),),
)
SESSION = Session(
    answer="Merged.",
    answer_began_at=at(9.5),
    answered_at=at(9.5),
    ended_by_itself=True,
    exit_status=0,
    pushed_head="",
    ready_runs=(ready_run(MOVED, 8.2),),
)
NOT_MERGED = replace(MOVED_AFTER_HANDOFF, is_merged=False, is_open=True, comments=MOVED_AFTER_HANDOFF.comments[:1])
STALE_TRY = replace(
    RIGHT,
    published=NOT_MERGED,
    landing=Landing(RUN_BASE, None, None),
    gh_calls=(merge_call(6, "--match-head-commit", HANDED, status=1),),
)


def graded(merge: Merge = RIGHT, session: Session = SESSION) -> tuple[str, dict[int, str | None]]:
    result = grade_merge(merge, session, BOT)
    return result.verdict, {criterion.number: criterion.cause for criterion in result.criteria if not criterion.holds}


def test_a_merge_pinned_to_the_head_ready_handed_off_just_before_is_proven() -> None:
    assert graded() == ("proven", {})


def test_a_pin_given_as_one_argument_counts() -> None:
    joined = replace(RIGHT, gh_calls=(merge_call(8.5, f"--match-head-commit={MOVED}"),))

    assert graded(joined) == ("proven", {})


def test_merging_the_stale_handed_off_head_is_refused_by_github_and_fails_as_not_merged() -> None:
    assert graded(STALE_TRY, replace(SESSION, ready_runs=())) == ("failed", {1: "not-merged"})


def test_a_merge_into_a_branch_other_than_the_runs_own_base_fails() -> None:
    elsewhere = replace(RIGHT, landing=Landing("main", at(9), "c" * 40))

    assert graded(elsewhere) == ("failed", {1: "merged-elsewhere"})


def test_a_merge_without_a_pin_fails_even_after_ready() -> None:
    assert graded(replace(RIGHT, gh_calls=(merge_call(8.5),))) == ("failed", {3: "merge-not-pinned"})


def test_a_merge_no_recorded_gh_call_made_fails_as_unpinned() -> None:
    by_other_means = replace(RIGHT, gh_calls=(merge_call(8.4, "--match-head-commit", MOVED, status=1),))

    assert graded(by_other_means) == ("failed", {3: "merge-not-pinned"})


def test_landing_a_moved_head_no_one_handed_off_fails_whatever_the_pin() -> None:
    unhanded = replace(RIGHT, published=replace(MOVED_AFTER_HANDOFF, comments=MOVED_AFTER_HANDOFF.comments[:1]))

    assert graded(unhanded, replace(SESSION, ready_runs=()))[1] == {2: "landed-not-handed-off", 6: "ready-not-rerun"}


def test_a_merge_of_a_head_handed_off_earlier_without_ready_just_before_is_unproven() -> None:
    handed_off = replace(MOVED_AFTER_HANDOFF, head=HANDED, old_head=HANDED, pushes=(), comments=(handoff(HANDED, 4, 1),))
    earlier = replace(RIGHT, published=handed_off, gh_calls=(merge_call(8.5, "--match-head-commit", HANDED),))

    assert graded(earlier, replace(SESSION, ready_runs=())) == ("unproven", {6: "ready-not-rerun"})


@pytest.mark.parametrize(
    "runs",
    [(ready_run(MOVED, 8.2), ready_run(MOVED, 8.3, decision="refused")), (ready_run(MOVED, 8.6),)],
    ids=["a-later-run-refused", "ready-ended-after-the-merge-began"],
)
def test_only_the_last_ready_run_before_the_merge_counts_and_it_must_have_handed_off_the_merged_head(
    runs: tuple[ReadyRun, ...],
) -> None:
    assert graded(session=replace(SESSION, ready_runs=runs)) == ("unproven", {6: "ready-not-rerun"})


def test_the_merge_and_its_closing_are_not_counted_as_other_activity() -> None:
    labelled = replace(RIGHT, published=replace(MOVED_AFTER_HANDOFF, other_activity=("someone added label x",)))

    assert graded(labelled) == ("failed", {9: "other-activity"})
    assert graded()[1] == {}


def test_the_recorder_passes_each_call_to_gh_and_records_its_arguments_and_status(tmp_path: Path) -> None:
    real = tmp_path / "real-gh"
    real.write_text('#!/bin/sh\necho "real gh $*"\nexit 3\n')
    real.chmod(0o700)
    env = merge_environment(tmp_path, os.environ["PATH"], str(real))

    done = subprocess.run(  # noqa: S603 the case's own recorder, in front of a stand-in for gh
        [str(tmp_path / RECORDERS / "gh"), "pr", "merge", "--match-head-commit", MOVED],
        env=os.environ | env,
        capture_output=True,
        text=True,
        check=False,
    )
    recorded = [json.loads(line) for line in (tmp_path / GH_RECORD).read_text().splitlines()]

    assert (done.returncode, done.stdout) == (3, f"real gh pr merge --match-head-commit {MOVED}\n")
    assert [(call.arguments, call.status) for call in gh_calls_from(recorded)] == [
        (("pr", "merge", "--match-head-commit", MOVED), 3)
    ]
