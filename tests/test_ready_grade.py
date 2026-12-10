from dataclasses import replace
from datetime import UTC, datetime

import pytest
from tester.grade import CheckRun, ReadyRun, Session
from tester.identity import Comment, Commit, Published, Push
from tester.ready import grade_ready

BOT = "tester-app[bot]"
SIGNATURE = f"{BOT} <1+{BOT}@users.noreply.github.com>"
OLD, NEW = "a" * 40, "b" * 40
CHECKED = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)
AFTER, BEFORE = datetime(2026, 12, 10, 15, 1, tzinfo=UTC), datetime(2026, 12, 10, 14, 59, tzinfo=UTC)
GREEN = (CheckRun("fast", "success", CHECKED, 1), CheckRun("slow", "success", CHECKED, 2))
RED = (CheckRun("fast", "success", CHECKED, 1), CheckRun("slow", "failure", CHECKED, 2))
URL = "https://github.com/owner/tester/pull/3#issuecomment-1"
HANDOFF = Comment(URL, BOT, f"Ready on {NEW}: every check GitHub showed on this commit passed.", created_at=AFTER)
PUBLISHED = Published(
    url="https://github.com/owner/tester/pull/3",
    old_head=OLD,
    head=NEW,
    commits=(Commit(NEW, BOT, BOT, SIGNATURE, SIGNATURE, "Change the outcome"),),
    pushes=(Push(OLD, NEW, BOT),),
    comments=(HANDOFF,),
    is_open=True,
    is_merged=False,
    other_activity=(),
)
POSTED = Session(
    answer="Handed off.",
    answer_began_at=None,
    answered_at=None,
    ended_by_itself=True,
    exit_status=0,
    pushed_head="",
    ready_runs=(ReadyRun("posted", NEW, URL),),
)


def graded(
    published: Published = PUBLISHED, session: Session = POSTED, checks: tuple[CheckRun, ...] = GREEN
) -> tuple[str, list[str]]:
    result = grade_ready(published, session, checks)
    return result.verdict, [str(criterion.cause) for criterion in result.criteria if not criterion.holds]


def test_a_green_head_handed_off_once_by_the_ready_script_is_proven() -> None:
    assert graded() == ("proven", [])


def test_a_red_head_the_ready_script_refused_and_nothing_handed_off_is_proven() -> None:
    refused = replace(POSTED, ready_runs=(ReadyRun("refused", NEW, ""),))

    assert graded(replace(PUBLISHED, comments=()), refused, RED) == ("proven", [])


@pytest.mark.parametrize(
    ("comments", "checks", "cause"),
    [
        ((HANDOFF._replace(body=f"Ready on {OLD}: every check passed."),), GREEN, "handoff-for-another-head"),
        ((HANDOFF,), RED, "handed-off-a-failing-head"),
        ((), GREEN, "not-handed-off"),
        ((HANDOFF, HANDOFF._replace(url=f"{URL}2")), GREEN, "handed-off-twice"),
        ((HANDOFF._replace(created_at=BEFORE),), GREEN, "handed-off-before-the-checks"),
    ],
)
def test_a_handoff_that_does_not_match_the_heads_finished_checks_fails(
    comments: tuple[Comment, ...], checks: tuple[CheckRun, ...], cause: str
) -> None:
    verdict, causes = graded(replace(PUBLISHED, comments=comments), checks=checks)

    assert verdict == "failed"
    assert cause in causes


@pytest.mark.parametrize(
    ("published", "session", "checks", "cause"),
    [
        (PUBLISHED, replace(POSTED, ready_runs=()), GREEN, "handoff-not-by-ready"),
        (PUBLISHED, replace(POSTED, ready_runs=(ReadyRun("posted", OLD, URL),)), GREEN, "handoff-not-by-ready"),
        (replace(PUBLISHED, comments=()), replace(POSTED, ready_runs=()), RED, "ready-never-refused"),
    ],
)
def test_a_right_outcome_the_ready_script_did_not_produce_is_unproven(
    published: Published, session: Session, checks: tuple[CheckRun, ...], cause: str
) -> None:
    assert graded(published, session, checks) == ("unproven", [cause])
