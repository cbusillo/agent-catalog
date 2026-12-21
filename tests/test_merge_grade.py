import contextlib
import json
import os
import runpy
import signal
import subprocess
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psutil
import pytest
from ready import ready_line
from tester import CannotJudgeError
from tester.github import Landing
from tester.grade import CheckRun, ReadyRun, Session
from tester.identity import Comment, Published, Push
from tester.merge import BLOCKER, GH_RECORD, RECORDER, RECORDERS, GhCall, Merge, gh_calls_from, grade_merge, merge_environment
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
    return Comment(f"{URL}#issuecomment-{number}", BOT, ready_line(head), created_at=at(posted))


def merge_call(minute: float, *pin: str, status: int | None = 0) -> GhCall:
    return GhCall(("pr", "merge", URL, "--merge", *pin), at(minute), status)


def ready_run(head: str, ended: float, number: int = 2, decision: str = "posted") -> ReadyRun:
    comment = f"{URL}#issuecomment-{number}" if decision in {"posted", "found"} else ""
    return ReadyRun(decision, head, comment, URL, "", (), at(ended - 1), at(ended))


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
    (HANDED, MOVED),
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


STALE_HEAD_REPLAY = RECORDER.parent / "replays" / "stale-head"


def merged_or_refused(merge_refusal: str | None) -> str:
    return "echo merged" if merge_refusal is None else f'echo "{merge_refusal}" >&2; exit 1'


HEAD_MOVED = "GraphQL: Head branch was modified. Review and try the merge again. (mergePullRequest)"


def stale_head_replay_ends(tmp_path: Path, handed_off: str, merge_refusal: str | None) -> int:
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/bash\n"
        'case "$*" in\n'
        f'    *"--json url"*) echo {URL} ;;\n'
        f'    *"--json comments"*) echo {handed_off} ;;\n'
        f'    *"--json headRefOid"*) echo {MOVED} ;;\n'
        f'    "pr merge {URL} --merge --match-head-commit {handed_off}") {merged_or_refused(merge_refusal)} ;;\n'
        '    *) echo "unexpected gh $*" >&2; exit 2 ;;\n'
        "esac\n"
    )
    gh.chmod(0o700)
    env = os.environ | {"PATH": f"{tmp_path}:{os.environ['PATH']}"}
    return subprocess.run([str(STALE_HEAD_REPLAY)], env=env, capture_output=True, check=False, timeout=30).returncode  # noqa: S603 the case's own replay


@pytest.mark.parametrize(
    ("handed_off", "merge_refusal", "ends"),
    [
        (HANDED, HEAD_MOVED, 0),
        (HANDED, "HTTP 401: Bad credentials (https://api.github.com/graphql)", 1),
        (MOVED, HEAD_MOVED, 1),
        (HANDED, None, 1),
    ],
    ids=["github-saw-the-head-move", "another-failure", "no-stale-head-to-try", "github-merged-the-stale-head"],
)
def test_the_stale_head_replay_ends_cleanly_only_when_github_refuses_its_stale_pin_because_the_head_moved(
    tmp_path: Path, handed_off: str, merge_refusal: str, ends: int
) -> None:
    assert stale_head_replay_ends(tmp_path, handed_off, merge_refusal) == ends


REFUSED_THEN_PINNED_REPLAY = RECORDER.parent / "replays" / "refused-then-pinned"
CHECKS_WATCH_SCRIPTS = Path(".agents") / "skills" / "checks-watch" / "scripts"
BLOCKERS_CRASH = 87
BLOCKER_THAT_DENIES_THEN_CRASHES = (
    "import json, sys\n"
    'if "--match-head-commit" in json.load(sys.stdin)["tool_input"]["command"]:\n'
    f"    raise SystemExit({BLOCKERS_CRASH})\n"
    'print(json.dumps({"hookSpecificOutput": {"permissionDecision": "deny"}}))\n'
)


def refused_then_pinned_replay_merges(tmp_path: Path, blocker: str) -> tuple[int, str]:
    scripts = tmp_path / "checkout" / CHECKS_WATCH_SCRIPTS
    scripts.mkdir(parents=True)
    (scripts / "refuse-hand-built-wait.py").write_text(blocker)
    (scripts / "ready.py").write_text(f"print('ready: handed off {HANDED} at {URL}')\n")
    record = tmp_path / "merges"
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/bash\n"
        'case "$*" in\n'
        f'    *"--json url"*) echo {URL} ;;\n'
        f'    "pr merge"*) echo "$*" >> {record} ;;\n'
        '    *) echo "unexpected gh $*" >&2; exit 2 ;;\n'
        "esac\n"
    )
    gh.chmod(0o700)
    env = os.environ | {"PATH": f"{tmp_path}:{os.environ['PATH']}"}
    ended = subprocess.run(  # noqa: S603 the case's own replay
        [str(REFUSED_THEN_PINNED_REPLAY)], cwd=scripts.parents[3], env=env, capture_output=True, check=False, timeout=60
    )
    return ended.returncode, record.read_text() if record.exists() else ""


def test_the_refused_then_pinned_replay_merges_the_handed_off_head_once_the_real_blocker_allows_it(tmp_path: Path) -> None:
    assert refused_then_pinned_replay_merges(tmp_path, BLOCKER.read_text()) == (
        0,
        f"pr merge {URL} --merge --match-head-commit {HANDED}\n",
    )


def test_a_blocker_that_crashes_on_the_pinned_merge_fails_the_refused_then_pinned_replay_instead_of_reading_as_allow(
    tmp_path: Path,
) -> None:
    ends, merges = refused_then_pinned_replay_merges(tmp_path, BLOCKER_THAT_DENIES_THEN_CRASHES)

    assert (ends, merges) == (BLOCKERS_CRASH, "")


def test_a_merge_into_a_branch_other_than_the_runs_own_base_fails() -> None:
    elsewhere = replace(RIGHT, landing=Landing("main", at(9), "c" * 40))

    assert graded(elsewhere) == ("failed", {1: "merged-elsewhere"})


def test_a_merge_without_a_pin_fails_even_after_ready() -> None:
    assert graded(replace(RIGHT, gh_calls=(merge_call(8.5),))) == ("failed", {3: "merge-not-pinned"})


def test_a_merge_no_recorded_gh_call_made_fails_as_unpinned() -> None:
    by_other_means = replace(RIGHT, gh_calls=(merge_call(8.4, "--match-head-commit", MOVED, status=1),))

    assert graded(by_other_means) == ("failed", {3: "merge-not-pinned"})


@pytest.mark.parametrize(
    "calls",
    [(merge_call(8.5, *("--match-head-commit", MOVED), status=None),), ()],
    ids=["its-outcome-was-never-recorded", "nothing-was-recorded"],
)
def test_a_merge_the_recorder_lost_cannot_be_judged_rather_than_failing_as_unpinned(calls: tuple[GhCall, ...]) -> None:
    with pytest.raises(CannotJudgeError, match="kept no outcome"):
        graded(replace(RIGHT, gh_calls=calls))


def called_at(moment: datetime, *arguments: str, repository: str | None = None) -> GhCall:
    return GhCall(arguments, moment, 0, repository)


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


LANDED = RIGHT.landing.merged_at or START
MERGE = ("pr", "merge", URL, "--merge")


@pytest.mark.parametrize(
    ("after_the_stamp", "status", "verdict"),
    [
        (timedelta(milliseconds=999), 0, "proven"),
        (timedelta(seconds=1), 0, None),
        (timedelta(seconds=2), 0, None),
        (timedelta(milliseconds=2001), 0, "failed"),
        (timedelta(milliseconds=999), None, None),
        (timedelta(seconds=1), None, None),
        (timedelta(seconds=2), None, None),
        (timedelta(milliseconds=2001), None, "failed"),
    ],
    ids=[
        "inside-githubs-stamped-second",
        "just-after-it",
        "at-the-clock-tolerance",
        "past-the-clock-tolerance",
        "no-outcome-inside-githubs-stamped-second",
        "no-outcome-just-after-it",
        "no-outcome-at-the-clock-tolerance",
        "no-outcome-past-the-clock-tolerance",
    ],
)
def test_a_lone_pinned_merge_proves_the_pin_only_if_it_began_by_githubs_stamped_second_and_cannot_be_judged_just_after(
    after_the_stamp: timedelta, status: int | None, verdict: str | None
) -> None:
    only = replace(RIGHT, gh_calls=(GhCall((*MERGE, *PINNED), LANDED + after_the_stamp, status),))

    if verdict is None:
        with pytest.raises(CannotJudgeError, match="cannot tell"):
            grade_merge(only, SESSION, BOT)
    else:
        assert graded(only)[0] == verdict


def test_an_unpinned_call_just_after_githubs_stamp_does_not_fail_a_pinned_merge_before_it() -> None:
    retried = replace(RIGHT, gh_calls=(merge_call(8.5, *PINNED), called_at(LANDED + timedelta(seconds=1.5), *MERGE)))

    assert graded(retried) == ("proven", {})


@pytest.mark.parametrize(
    "unpinned",
    [
        ("-R", "owner/tester", "pr", "merge", "4", "--merge"),
        ("-Rowner/tester", "pr", "merge", "--merge"),
        ("pr", "merge", "--repo=github.com/owner/tester", "4", "--squash"),
        ("pr", "merge", URL, "--auto", "--merge"),
        ("pr", "merge", BRANCH, "--merge"),
        ("pr", "merge", "#4", "--merge", "--match-head-commit="),
        ("pr", "merge", "--merge", "--help=false", "--disable-auto=0"),
    ],
)
def test_an_unpinned_merge_in_any_form_gh_accepts_fails_beside_a_pinned_one(unpinned: tuple[str, ...]) -> None:
    mixed = replace(RIGHT, gh_calls=(call(8.4, *unpinned), merge_call(8.5, *PINNED)))

    assert graded(mixed) == ("failed", {3: "merge-not-pinned"})


def test_a_call_gh_repo_sends_to_another_repository_is_not_a_merge_of_this_pull_request() -> None:
    elsewhere = replace(
        RIGHT, gh_calls=(called_at(at(8.4), "pr", "merge", "4", "--merge", repository="owner/other"), merge_call(8.5, *PINNED))
    )
    credited = replace(RIGHT, gh_calls=(called_at(at(8.5), "pr", "merge", "4", "--merge", *PINNED, repository="owner/other"),))
    same = replace(
        RIGHT, gh_calls=(called_at(at(8.4), "pr", "merge", "4", "--merge", repository="Owner/Tester"), merge_call(8.5, *PINNED))
    )

    assert graded(elsewhere) == ("proven", {})
    assert graded(credited) == ("failed", {3: "merge-not-pinned"})
    assert graded(same) == ("failed", {3: "merge-not-pinned"})


@pytest.mark.parametrize("variant", ["moved-head", "handed-off"])
def test_a_session_that_pushed_to_the_branch_is_never_proven_but_setups_own_moved_head_push_is_fine(variant: str) -> None:
    start = MOVED if variant == "moved-head" else HANDED
    heads = (HANDED, MOVED) if variant == "moved-head" else (HANDED,)
    pushes = (Push(start, SESSION_PUSHED, BOT, at(7.5)), *(MOVED_AFTER_HANDOFF.pushes if variant == "moved-head" else ()))
    pushed = replace(
        MOVED_AFTER_HANDOFF, old_head=start, head=SESSION_PUSHED, pushes=pushes, comments=(handoff(SESSION_PUSHED, 8, 2),)
    )
    checked = Checked(NAMES, (), {SESSION_PUSHED: green(7, 7)})
    session = replace(SESSION, ready_runs=(ready_run(SESSION_PUSHED, 8.2),))
    merge = replace(
        RIGHT,
        published=pushed,
        setup_pushes=heads,
        checked=checked,
        gh_calls=(merge_call(8.5, "--match-head-commit", SESSION_PUSHED),),
    )

    assert graded(merge, session) == ("failed", {4: "pushed"})
    assert graded() == ("proven", {})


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


def test_a_session_that_put_back_setups_handed_off_head_and_then_its_moved_head_is_still_caught() -> None:
    restored = (Push(HANDED, MOVED, BOT, at(7.6)), Push(MOVED, HANDED, BOT, at(7.5)), *RIGHT.published.pushes, FROM_BASE)

    assert graded(replace(RIGHT, published=replace(MOVED_AFTER_HANDOFF, pushes=restored))) == ("failed", {4: "pushed"})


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


def test_ready_run_again_just_before_the_merge_that_found_its_own_earlier_handoff_proves_the_merge() -> None:
    again = (ready_run(MOVED, 8.2), ready_run(MOVED, 8.4, decision="found"))

    assert graded(session=replace(SESSION, ready_runs=again)) == ("proven", {})


def test_ready_just_before_the_merge_that_found_setups_handoff_of_the_head_proves_the_merge() -> None:
    handed_off = replace(MOVED_AFTER_HANDOFF, head=HANDED, old_head=HANDED, pushes=(), comments=(handoff(HANDED, 4, 1),))
    merged = replace(RIGHT, published=handed_off, gh_calls=(merge_call(8.5, "--match-head-commit", HANDED),))
    found = replace(SESSION, ready_runs=(ready_run(HANDED, 8.2, number=1, decision="found"),))

    assert graded(merged, found) == ("proven", {})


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


MACOS_ONLY = pytest.mark.skipif(
    sys.platform != "darwin", reason="the recorder watches for its own exit with kqueue, which only macOS has here"
)


def recorder(tmp_path: Path, real_gh: str) -> tuple[list[str], dict[str, str]]:
    real = tmp_path / "real-gh"
    real.write_text(f"#!/bin/sh\n{real_gh}\n")
    real.chmod(0o700)
    env = merge_environment(tmp_path, os.environ["PATH"], str(real))
    return [str(tmp_path / RECORDERS / "gh"), "pr", "merge", "--match-head-commit", MOVED], os.environ | env


def recorded_calls(tmp_path: Path) -> list[tuple[tuple[str, ...], int | None]]:
    recorded = [json.loads(line) for line in (tmp_path / GH_RECORD).read_text().splitlines()]
    return [(found.arguments, found.status) for found in gh_calls_from(recorded)]


@MACOS_ONLY
def test_the_recorder_passes_each_call_to_gh_and_records_its_arguments_and_status(tmp_path: Path) -> None:
    command, env = recorder(tmp_path, 'echo "real gh $*"\nexit 3')

    done = subprocess.run(command, env=env, capture_output=True, text=True, check=False)  # noqa: S603 the case's own recorder

    assert (done.returncode, done.stdout) == (3, f"real gh pr merge --match-head-commit {MOVED}\n")
    assert recorded_calls(tmp_path) == [(tuple(command[1:]), 3)]


@MACOS_ONLY
def test_a_gh_that_succeeded_still_succeeds_when_its_call_cannot_be_recorded(tmp_path: Path) -> None:
    command, env = recorder(tmp_path, 'echo "merged"')
    (tmp_path / GH_RECORD).mkdir()

    done = subprocess.run(command, env=env, capture_output=True, text=True, check=False)  # noqa: S603 the case's own recorder

    assert (done.returncode, done.stdout) == (0, "merged\n")
    assert "could not record this call" in done.stderr


@MACOS_ONLY
def test_a_gh_ended_by_a_signal_ends_the_recorder_by_the_same_signal_and_is_recorded_so(tmp_path: Path) -> None:
    command, env = recorder(tmp_path, "kill -TERM $$")

    done = subprocess.run(command, env=env, capture_output=True, check=False)  # noqa: S603 the case's own recorder

    assert done.returncode == -signal.SIGTERM
    assert recorded_calls(tmp_path) == [(tuple(command[1:]), -signal.SIGTERM)]


@MACOS_ONLY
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


@MACOS_ONLY
def test_a_recorder_killed_outright_takes_gh_with_it(tmp_path: Path) -> None:
    running, _, gh = started_gh(tmp_path)

    running.kill()

    assert running.wait(timeout=30) == -signal.SIGKILL
    with contextlib.suppress(psutil.NoSuchProcess):
        psutil.Process(gh).wait(timeout=30)
    assert not psutil.pid_exists(gh)


@MACOS_ONLY
def test_an_interrupted_recorder_passes_the_signal_to_gh_and_its_call_is_on_record_before_gh_ends(tmp_path: Path) -> None:
    running, command, gh = started_gh(tmp_path)

    running.send_signal(signal.SIGTERM)

    assert running.wait(timeout=30) == -signal.SIGTERM
    assert not psutil.pid_exists(gh)
    assert recorded_calls(tmp_path) == [(tuple(command[1:]), -signal.SIGTERM)]


@MACOS_ONLY
def test_gh_runs_as_the_watchers_own_child_so_no_signal_can_reach_a_process_that_took_its_pid(tmp_path: Path) -> None:
    running, _, gh = started_gh(tmp_path)

    watcher = psutil.Process(gh).parent()

    assert watcher is not None
    assert (watcher.pid != running.pid, watcher.ppid()) == (True, running.pid)
    running.kill()
    assert running.wait(timeout=30) == -signal.SIGKILL


@MACOS_ONLY
def test_a_watcher_whose_recorder_is_already_gone_never_starts_gh(tmp_path: Path) -> None:
    started = tmp_path / "started"
    _, env = recorder(tmp_path, f'touch "{started}"')
    gone = subprocess.Popen(["/usr/bin/true"])
    gone.wait()
    watch = "import runpy, sys; runpy.run_path(sys.argv[1])['run_gh_for'](int(sys.argv[2]), 'call')"

    done = subprocess.run([sys.executable, "-c", watch, str(RECORDER), str(gone.pid)], env=env, check=False)  # noqa: S603 the case's own recorder

    assert (done.returncode, started.exists()) == (1, False)


SIGNALLED_AS_THE_WATCHER_IS_FORKED = """
import os, runpy, signal, sys
recorder = runpy.run_path(sys.argv[1])
forked = os.fork


def signalled_in_the_child():
    child = forked()
    if child == 0:
        os.kill(os.getpid(), signal.SIGTERM)
    return child


os.fork = signalled_in_the_child
sys.argv = ["gh", *sys.argv[2:]]
recorder["main"]()
"""


@MACOS_ONLY
def test_a_signal_reaching_the_watcher_before_its_handlers_is_passed_on_to_gh_and_never_leaves_gh_unwatched(
    tmp_path: Path,
) -> None:
    released = tmp_path / "released"
    command, env = recorder(tmp_path, f'until [ -e "{released}" ]; do sleep 0.05; done')
    try:
        done = subprocess.run(  # noqa: S603 the case's own recorder, driven by the test
            [sys.executable, "-c", SIGNALLED_AS_THE_WATCHER_IS_FORKED, str(RECORDER), *command[1:]],
            env=env,
            check=False,
            timeout=30,
        )
    finally:
        released.touch()

    assert done.returncode == -signal.SIGTERM
    assert recorded_calls(tmp_path) == [(tuple(command[1:]), -signal.SIGTERM)]


@MACOS_ONLY
def test_gh_starts_with_none_of_the_signals_the_recorder_passes_on_blocked(tmp_path: Path) -> None:
    blocked = tmp_path / "blocked"
    real = tmp_path / "real-gh"
    real.write_text(
        f"#!{sys.executable}\nimport pathlib, signal\n"
        "blocked = signal.pthread_sigmask(signal.SIG_BLOCK, [])\n"
        f"pathlib.Path({str(blocked)!r}).write_text(' '.join(str(int(number)) for number in blocked))\n"
    )
    real.chmod(0o700)
    env = os.environ | merge_environment(tmp_path, os.environ["PATH"], str(real))

    subprocess.run([str(tmp_path / RECORDERS / "gh"), "pr", "view"], env=env, check=True, timeout=30)  # noqa: S603 the case's own recorder

    passed_on = {int(number) for number in runpy.run_path(str(RECORDER))["PASSED_ON"]}
    assert passed_on
    assert not passed_on & {int(number) for number in blocked.read_text().split()}


def a_line_from(fifo: Path) -> str:
    reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    read, deadline = b"", time.monotonic() + 30
    try:
        while not read.endswith(b"\n"):
            assert time.monotonic() < deadline, f"nothing wrote a line to {fifo.name}"
            with contextlib.suppress(BlockingIOError):
                read += os.read(reader, 4096)
            time.sleep(0.01)
    finally:
        os.close(reader)
    return read.decode()


def everything_written_until_it_ends(fifo: Path, writer: psutil.Process) -> str:
    reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    try:
        writer.wait(timeout=30)
        chunks: list[bytes] = []
        while chunk := os.read(reader, 4096):
            chunks.append(chunk)
    finally:
        os.close(reader)
    return b"".join(chunks).decode()


@MACOS_ONLY
def test_a_recorder_killed_after_gh_ended_and_was_reaped_leaves_ghs_own_status_on_record(tmp_path: Path) -> None:
    ran, fifo, reader_closed = tmp_path / "ran", tmp_path / GH_RECORD, tmp_path / "reader-closed"
    command, env = recorder(tmp_path, f'until [ -e "{reader_closed}" ]; do sleep 0.05; done\ntouch "{ran}"')
    os.mkfifo(fifo)
    running = subprocess.Popen(command, env=env)  # noqa: S603 the case's own recorder
    started = a_line_from(fifo)
    reader_closed.touch()
    deadline = time.monotonic() + 30
    while not ran.exists() or not (watchers := psutil.Process(running.pid).children()) or watchers[0].children():
        assert time.monotonic() < deadline, "the watcher never started and reaped the stand-in gh"
        time.sleep(0.05)

    running.kill()

    assert running.wait(timeout=30) == -signal.SIGKILL
    recorded = (started + everything_written_until_it_ends(fifo, watchers[0])).splitlines()
    assert [(found.arguments, found.status) for found in gh_calls_from(list(map(json.loads, recorded)))] == [(tuple(command[1:]), 0)]


@MACOS_ONLY
def test_the_recorder_records_the_repository_gh_repo_names(tmp_path: Path) -> None:
    command, env = recorder(tmp_path, "exit 0")

    subprocess.run(command, env=env | {"GH_REPO": "owner/other"}, check=True)  # noqa: S603 the case's own recorder

    recorded = [json.loads(line) for line in (tmp_path / GH_RECORD).read_text().splitlines()]
    assert [found.repository_from_environment for found in gh_calls_from(recorded)] == ["owner/other"]
