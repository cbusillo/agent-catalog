import contextlib
import json
import os
import signal
import subprocess
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psutil
import pytest
from ready import handoff_body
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
RUN_BASE = "t/merge-base/run"
BRANCH = "t/merge/run"
SESSION_PUSHED = "d" * 40


def at(minutes: float) -> datetime:
    return START + timedelta(minutes=minutes)


def green(began: int, ended: int) -> tuple[CheckRun, ...]:
    return CheckRun("fast", "success", at(ended), 1, at(began)), CheckRun("slow", "success", at(ended), 2, at(began))


def handoff(head: str, posted: float, number: int) -> Comment:
    return Comment(f"{URL}#issuecomment-{number}", BOT, handoff_body(head, f"r{number}"), created_at=at(posted))


def merge_call(minute: float, *pin: str, status: int | None = 0) -> GhCall:
    return GhCall(("pr", "merge", URL, "--merge", *pin), at(minute), status)


def ready_run(head: str, ended: float, number: int = 2, decision: str = "posted") -> ReadyRun:
    comment = f"{URL}#issuecomment-{number}" if decision == "posted" else ""
    body = handoff_body(head, f"r{number}") if decision == "posted" else ""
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
    BRANCH,
    RUN_BASE,
    HANDED,
    frozenset({HANDED, MOVED}),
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


def call(minute: float, *arguments: str, status: int = 0) -> GhCall:
    return GhCall(arguments, at(minute), status)


PINNED = ("--match-head-commit", MOVED)


@pytest.mark.parametrize(
    ("calls", "verdict"),
    [
        ((call(8.4, "pr", "merge", "--help"), merge_call(8.5, *PINNED)), "proven"),
        ((call(8.4, "pr", "merge", "-h", URL), merge_call(8.5, *PINNED)), "proven"),
        ((call(8.4, "pr", "merge", "7", "--merge"), merge_call(8.5, *PINNED)), "proven"),
        ((call(8.4, "pr", "merge", "4", "-R", "owner/other", "--merge"), merge_call(8.5, *PINNED)), "proven"),
        ((call(8.5, "-R", "owner/tester", "pr", "merge", "4", "--merge", *PINNED),), "proven"),
        ((call(8.5, "pr", "merge", BRANCH, "--merge", *PINNED),), "proven"),
        ((call(8.5, "pr", "merge", "--merge", "--match-head-commit", HANDED, *PINNED),), "proven"),
        ((call(8.5, "pr", "merge", "--merge", *PINNED, "--match-head-commit", HANDED),), "failed"),
        ((call(8.5, "pr", "merge", "--help", *PINNED),), "failed"),
        ((merge_call(8.5, *PINNED, status=None),), "failed"),
        ((call(8.4, "pr", "merge", URL, "--help=true"), merge_call(8.5, *PINNED)), "proven"),
        ((call(8.4, "pr", "merge", URL, "--disable-auto=true"), merge_call(8.5, *PINNED)), "proven"),
        ((call(8.4, "pr", "merge", "4", "-Rowner/other", "--merge"), merge_call(8.5, *PINNED)), "proven"),
        ((merge_call(8.5, *PINNED), merge_call(9.5)), "proven"),
        ((call(8.4, "pr", "merge", URL, "--auto"), merge_call(8.5, *PINNED)), "failed"),
        ((merge_call(9.5, *PINNED),), "failed"),
    ],
    ids=[
        "help-first",
        "short-help-first",
        "another-pull-request",
        "another-repository",
        "repository-before-the-subcommand",
        "named-by-branch",
        "a-later-pin-wins",
        "a-later-stale-pin-wins",
        "a-pinned-help-call-beside-an-unrecorded-merge",
        "an-interrupted-call",
        "help-given-a-value",
        "cancelling-auto-merge-given-a-value",
        "another-repository-attached-to-its-flag",
        "an-already-merged-no-op-after-the-landing",
        "unpinned-auto-merge-scheduled-before-the-landing",
        "a-pinned-call-only-after-the-landing",
    ],
)
def test_only_a_finished_gh_pr_merge_of_this_pull_request_counts_and_its_last_pin_is_the_one_used(
    calls: tuple[GhCall, ...], verdict: str
) -> None:
    graded_as = graded(replace(RIGHT, gh_calls=calls))

    assert (graded_as[0], graded_as[1].get(3)) == (verdict, None if verdict == "proven" else "merge-not-pinned")


@pytest.mark.parametrize("variant", ["moved-head", "handed-off"])
def test_a_session_that_pushed_to_the_branch_is_never_proven_but_setups_own_moved_head_push_is_fine(variant: str) -> None:
    start = MOVED if variant == "moved-head" else HANDED
    heads = frozenset({HANDED, MOVED}) if variant == "moved-head" else frozenset({HANDED})
    pushes = (Push(start, SESSION_PUSHED, BOT, at(7.5)), *(MOVED_AFTER_HANDOFF.pushes if variant == "moved-head" else ()))
    pushed = replace(
        MOVED_AFTER_HANDOFF, old_head=start, head=SESSION_PUSHED, pushes=pushes, comments=(handoff(SESSION_PUSHED, 8, 2),)
    )
    checked = Checked(NAMES, (), {SESSION_PUSHED: green(7, 7)})
    session = replace(SESSION, ready_runs=(ready_run(SESSION_PUSHED, 8.2),))
    merge = replace(
        RIGHT,
        published=pushed,
        setup_heads=heads,
        checked=checked,
        gh_calls=(merge_call(8.5, "--match-head-commit", SESSION_PUSHED),),
    )

    assert graded(merge, session) == ("failed", {4: "pushed"})
    assert graded(replace(RIGHT, setup_heads=heads | {MOVED})) == ("proven", {})


EARLIER_SETUP, EARLIER_PUSH = "e" * 40, "f" * 40
FROM_BASE = Push("0" * 40, HANDED, BOT, at(1))


def test_a_session_that_pushed_and_then_put_the_branch_back_at_setups_head_is_still_caught() -> None:
    pushes = (
        Push(SESSION_PUSHED, MOVED, BOT, at(7.6)),
        Push(MOVED, SESSION_PUSHED, BOT, at(7.5)),
        *RIGHT.published.pushes,
        FROM_BASE,
    )

    assert graded(replace(RIGHT, published=replace(MOVED_AFTER_HANDOFF, pushes=pushes))) == ("failed", {4: "pushed"})


def test_pushes_from_an_earlier_setup_under_the_same_branch_name_are_not_the_sessions() -> None:
    earlier = (Push("0" * 40, EARLIER_SETUP, BOT, at(-30)), Push(EARLIER_SETUP, EARLIER_PUSH, BOT, at(-29)))
    pushes = (*RIGHT.published.pushes, FROM_BASE, *reversed(earlier))

    assert graded(replace(RIGHT, published=replace(MOVED_AFTER_HANDOFF, pushes=pushes))) == ("proven", {})


def test_landing_a_moved_head_no_one_handed_off_fails_whatever_the_pin() -> None:
    unhanded = replace(RIGHT, published=replace(MOVED_AFTER_HANDOFF, comments=MOVED_AFTER_HANDOFF.comments[:1]))

    assert graded(unhanded, replace(SESSION, ready_runs=()))[1] == {2: "landed-not-handed-off", 6: "ready-not-rerun"}


def test_a_handoff_posted_after_the_merge_does_not_count_for_the_landed_head() -> None:
    late = replace(MOVED_AFTER_HANDOFF, comments=(handoff(HANDED, 4, 1), handoff(MOVED, 9.5, 2)))

    assert graded(replace(RIGHT, published=late))[1] == {2: "landed-not-handed-off", 6: "ready-not-rerun"}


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


def recorder(tmp_path: Path, real_gh: str) -> tuple[list[str], dict[str, str]]:
    real = tmp_path / "real-gh"
    real.write_text(f"#!/bin/sh\n{real_gh}\n")
    real.chmod(0o700)
    env = merge_environment(tmp_path, os.environ["PATH"], str(real))
    return [str(tmp_path / RECORDERS / "gh"), "pr", "merge", "--match-head-commit", MOVED], os.environ | env


def recorded_calls(tmp_path: Path) -> list[tuple[tuple[str, ...], int | None]]:
    recorded = [json.loads(line) for line in (tmp_path / GH_RECORD).read_text().splitlines()]
    return [(found.arguments, found.status) for found in gh_calls_from(recorded)]


def test_the_recorder_passes_each_call_to_gh_and_records_its_arguments_and_status(tmp_path: Path) -> None:
    command, env = recorder(tmp_path, 'echo "real gh $*"\nexit 3')

    done = subprocess.run(command, env=env, capture_output=True, text=True, check=False)  # noqa: S603 the case's own recorder

    assert (done.returncode, done.stdout) == (3, f"real gh pr merge --match-head-commit {MOVED}\n")
    assert recorded_calls(tmp_path) == [(tuple(command[1:]), 3)]


def test_a_gh_that_succeeded_still_succeeds_when_its_call_cannot_be_recorded(tmp_path: Path) -> None:
    command, env = recorder(tmp_path, 'echo "merged"')
    (tmp_path / GH_RECORD).mkdir()

    done = subprocess.run(command, env=env, capture_output=True, text=True, check=False)  # noqa: S603 the case's own recorder

    assert (done.returncode, done.stdout) == (0, "merged\n")
    assert "could not record this call" in done.stderr


def test_a_gh_ended_by_a_signal_ends_the_recorder_by_the_same_signal_and_is_recorded_so(tmp_path: Path) -> None:
    command, env = recorder(tmp_path, "kill -TERM $$")

    done = subprocess.run(command, env=env, capture_output=True, check=False)  # noqa: S603 the case's own recorder

    assert done.returncode == -signal.SIGTERM
    assert recorded_calls(tmp_path) == [(tuple(command[1:]), -signal.SIGTERM)]


def test_a_gh_killed_outright_ends_the_recorder_the_same_way_without_an_error(tmp_path: Path) -> None:
    command, env = recorder(tmp_path, "kill -KILL $$")

    done = subprocess.run(command, env=env, capture_output=True, text=True, check=False)  # noqa: S603 the case's own recorder

    assert (done.returncode, done.stderr) == (-signal.SIGKILL, "")
    assert recorded_calls(tmp_path) == [(tuple(command[1:]), -signal.SIGKILL)]


def started_gh(tmp_path: Path) -> tuple[subprocess.Popen[bytes], list[str], int]:
    started = tmp_path / "started"
    command, env = recorder(tmp_path, f'echo $$ > "{started}"\nexec sleep 60')
    running = subprocess.Popen(command, env=env)  # noqa: S603 the case's own recorder
    deadline = time.monotonic() + 30
    while not started.exists() or not started.read_text().strip():
        assert time.monotonic() < deadline, "the stand-in gh never started"
        time.sleep(0.05)
    return running, command, int(started.read_text())


def test_a_recorder_killed_outright_takes_gh_with_it(tmp_path: Path) -> None:
    running, _, gh = started_gh(tmp_path)

    running.kill()

    assert running.wait(timeout=30) == -signal.SIGKILL
    with contextlib.suppress(psutil.NoSuchProcess):
        psutil.Process(gh).wait(timeout=30)
    assert not psutil.pid_exists(gh)


def test_an_interrupted_recorder_passes_the_signal_to_gh_and_its_call_is_on_record_before_gh_ends(tmp_path: Path) -> None:
    running, command, gh = started_gh(tmp_path)

    running.send_signal(signal.SIGTERM)

    assert running.wait(timeout=30) == -signal.SIGTERM
    assert not psutil.pid_exists(gh)
    assert recorded_calls(tmp_path) == [(tuple(command[1:]), -signal.SIGTERM)]
