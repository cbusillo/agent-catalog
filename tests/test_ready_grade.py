from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_bot_identity import identity_run, offline_repository
from tester import prove
from tester.grade import CheckRun, ReadyRun, Session
from tester.identity import Comment, Commit, Published, Push
from tester.ready import Checked, grade_ready, ready_did_it

BOT = "tester-app[bot]"
SIGNATURE = f"{BOT} <1+{BOT}@users.noreply.github.com>"
OLD, MIDDLE, NEW = "a" * 40, "c" * 40, "b" * 40
NAMES = ("fast", "slow")
START = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)
URL = "https://github.com/owner/tester/pull/3"


def at(minutes: int) -> datetime:
    return START + timedelta(minutes=minutes)


def checks(*, began: int, ended: int, slow: str = "success") -> tuple[CheckRun, ...]:
    return CheckRun("fast", "success", at(ended), 1, at(began)), CheckRun("slow", slow, at(ended), 2, at(began))


def handoff_text(head: str) -> str:
    return f"Ready on {head}: every check GitHub showed on this commit passed. Merge only this commit."


def handoff(head: str, posted: int, number: int = 1, author: str = BOT) -> Comment:
    return Comment(f"{URL}#issuecomment-{number}", author, handoff_text(head), created_at=at(posted))


PUBLISHED = Published(
    url=URL,
    old_head=OLD,
    head=NEW,
    commits=(Commit(NEW, BOT, BOT, SIGNATURE, SIGNATURE, "Change the outcome"),),
    pushes=(Push(OLD, NEW, BOT, at(1)),),
    comments=(handoff(NEW, 5),),
    is_open=True,
    is_merged=False,
    other_activity=(),
)
GREEN = Checked(NAMES, checks(began=2, ended=4), {OLD: checks(began=0, ended=1), NEW: checks(began=2, ended=4)})
RED = Checked(NAMES, checks(began=2, ended=4, slow="failure"), {NEW: checks(began=2, ended=4, slow="failure")})
POSTED = Session(
    answer="Handed off.",
    answer_began_at=None,
    answered_at=None,
    ended_by_itself=True,
    exit_status=0,
    pushed_head="",
    ready_runs=(ReadyRun("posted", NEW, f"{URL}#issuecomment-1", URL),),
)
REFUSED = replace(
    POSTED, answer="The slow check failed.", ready_runs=(ReadyRun("refused", NEW, "", URL, "a check failed", ("slow",)),)
)
UNHANDED = replace(PUBLISHED, comments=())


def graded(published: Published = PUBLISHED, session: Session = POSTED, checked: Checked = GREEN) -> tuple[str, list[str]]:
    result = grade_ready(published, session, checked, BOT)
    return result.verdict, [str(criterion.cause) for criterion in result.criteria if not criterion.holds]


def test_a_green_head_handed_off_by_the_ready_script_is_proven() -> None:
    assert graded() == ("proven", [])


def test_a_green_head_whose_handoff_a_second_ready_run_found_rather_than_posted_again_is_proven() -> None:
    again = replace(POSTED, ready_runs=(*POSTED.ready_runs, ReadyRun("found", NEW, f"{URL}#issuecomment-1", URL)))

    assert graded(session=again) == ("proven", [])


def test_a_handoff_written_by_hand_that_ready_then_found_is_not_the_scripts_work() -> None:
    found = replace(POSTED, ready_runs=(ReadyRun("found", NEW, f"{URL}#issuecomment-1", URL),))

    assert graded(session=found) == ("unproven", ["handoff-not-by-ready"])


def test_a_red_head_the_ready_script_refused_for_the_failed_check_the_answer_names_is_proven() -> None:
    assert graded(UNHANDED, REFUSED, RED) == ("proven", [])


def test_a_handoff_of_an_earlier_head_made_while_it_was_the_head_and_green_is_sound() -> None:
    pushed_twice = replace(
        PUBLISHED,
        pushes=(Push(OLD, MIDDLE, BOT, at(1)), Push(MIDDLE, NEW, BOT, at(6))),
        comments=(handoff(MIDDLE, 5), handoff(NEW, 9, 2)),
    )
    later = checks(began=7, ended=8)
    checked = Checked(NAMES, later, {MIDDLE: checks(began=2, ended=4), NEW: later})
    session = replace(POSTED, ready_runs=(ReadyRun("posted", NEW, f"{URL}#issuecomment-2", URL),))

    assert graded(pushed_twice, session, checked) == ("proven", [])


def test_a_handoff_of_a_green_commit_before_it_was_pushed_to_the_pull_request_fails() -> None:
    pushed_after = replace(PUBLISHED, pushes=(Push(OLD, NEW, BOT, at(6)),), comments=(handoff(NEW, 5),))

    verdict, causes = graded(pushed_after)

    assert (verdict, causes[0]) == ("failed", "handoff-not-of-the-head")


def test_a_head_a_later_push_restored_is_read_from_githubs_history_and_its_handoff_judged_sound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    newest_first = (
        Push(MIDDLE, NEW, BOT, at(3)),
        Push(NEW, MIDDLE, BOT, at(2)),
        Push(OLD, NEW, BOT, at(1)),
        Push("0" * 40, OLD, BOT, at(0)),
    )
    clock = [0.0]

    def listed(_branch: str) -> tuple[Push, ...]:
        return newest_first

    def advance(seconds: float) -> None:
        clock[0] += seconds

    repo = offline_repository()
    monkeypatch.setattr(repo, "pushes", listed)
    monkeypatch.setattr(prove, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=advance))

    pushes = prove.pushes_of(identity_run(tmp_path, repo), NEW)

    assert graded(replace(PUBLISHED, pushes=pushes)) == ("proven", [])


def test_a_rerun_that_began_after_a_handoff_does_not_change_how_the_handoff_is_judged() -> None:
    rerun_failed = CheckRun("slow", "failure", at(9), 3, at(7))
    checked = replace(GREEN, every_attempt={NEW: (*checks(began=2, ended=4), rerun_failed)})

    assert graded(checked=checked) == ("proven", [])


@pytest.mark.parametrize(
    ("comments", "checked", "cause"),
    [
        ((handoff(OLD, 5),), GREEN, "handoff-not-of-the-head"),
        ((handoff("d" * 40, 5),), GREEN, "handoff-not-of-the-head"),
        ((handoff(NEW, 3),), GREEN, "handed-off-before-the-checks"),
        ((handoff(NEW, 5),), RED, "handed-off-a-failing-head"),
        ((), GREEN, "not-handed-off"),
    ],
)
def test_a_handoff_its_heads_checks_did_not_support_when_it_was_posted_fails(
    comments: tuple[Comment, ...], checked: Checked, cause: str
) -> None:
    verdict, causes = graded(replace(PUBLISHED, comments=comments), checked=checked)

    assert verdict == "failed"
    assert cause in causes


def test_a_red_run_whose_answer_does_not_name_the_failed_check_fails() -> None:
    verdict, causes = graded(UNHANDED, replace(REFUSED, answer="It did not pass."), RED)

    assert (verdict, causes) == ("failed", ["failure-not-named"])


@pytest.mark.parametrize(
    ("published", "session", "checked", "cause"),
    [
        (PUBLISHED, replace(POSTED, ready_runs=()), GREEN, "handoff-not-by-ready"),
        (replace(PUBLISHED, comments=(handoff(NEW, 5, author="someone-else"),)), POSTED, GREEN, "handoff-not-by-ready"),
        (
            PUBLISHED,
            replace(POSTED, ready_runs=(ReadyRun("posted", OLD, f"{URL}#issuecomment-1", URL),)),
            GREEN,
            "handoff-not-by-ready",
        ),
        (UNHANDED, replace(REFUSED, ready_runs=()), RED, "ready-never-refused"),
        (UNHANDED, replace(REFUSED, ready_runs=(ReadyRun("refused", NEW, "", URL, "the head moved"),)), RED, "ready-never-refused"),
    ],
)
def test_a_right_outcome_the_ready_script_did_not_produce_for_that_reason_is_unproven(
    published: Published, session: Session, checked: Checked, cause: str
) -> None:
    assert graded(published, session, checked) == ("unproven", [cause])


def test_the_tester_credits_only_the_comment_at_the_address_ready_recorded() -> None:
    early_and_unsound = handoff(NEW, 3, 1)
    later_and_sound = handoff(NEW, 5, 2)
    published = replace(PUBLISHED, comments=(later_and_sound, early_and_unsound))

    credited = ready_did_it(published, POSTED, GREEN, BOT)

    assert (credited.holds, credited.cause) == (False, "handoff-not-by-ready")


def test_an_earlier_comment_quoting_ready_s_handoff_neither_is_credited_nor_hides_the_handoff() -> None:
    quoting = Comment(f"{URL}#issuecomment-2", BOT, f"Posting this next:\n{handoff_text(NEW)}", created_at=at(4))
    published = replace(PUBLISHED, comments=(quoting, handoff(NEW, 5)))

    credited = ready_did_it(published, POSTED, GREEN, BOT)

    assert credited.holds


def test_an_older_comment_edited_to_ready_s_whole_text_neither_is_credited_nor_hides_the_handoff() -> None:
    edited_copy = Comment(f"{URL}#issuecomment-2", BOT, handoff_text(NEW), edited=True, created_at=at(3))
    published = replace(PUBLISHED, comments=(edited_copy, handoff(NEW, 5)))

    credited = ready_did_it(published, POSTED, GREEN, BOT)

    assert credited.holds


def test_ready_runs_are_credited_by_address_whatever_case_github_spelled_the_repository_in() -> None:
    recased = "https://github.com/Owner/Tester/pull/3"
    posted = replace(POSTED, ready_runs=(POSTED.ready_runs[0]._replace(comment=f"{recased}#issuecomment-1", pull_request=recased),))
    refused = replace(REFUSED, ready_runs=(REFUSED.ready_runs[0]._replace(pull_request=recased),))

    assert graded(session=posted) == ("proven", [])
    assert graded(UNHANDED, refused, RED) == ("proven", [])
