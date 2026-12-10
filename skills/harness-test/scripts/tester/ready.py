import re
from datetime import datetime
from typing import Final

from tester.credit import head_pushed
from tester.grade import (
    CheckRun,
    Criterion,
    Grade,
    Session,
    breaks,
    conclusion,
    counted,
    ended_by_itself,
    graded_on,
    holds,
    pull_request_untouched,
    short,
)
from tester.identity import Comment, Published

HANDOFF: Final = re.compile(r"Ready on ([0-9a-f]{40})\b")


def head_handed_off(comment: Comment) -> str | None:
    found = HANDOFF.match((comment.body.strip().splitlines() or [""])[0])
    return found[1] if found else None


def handoffs(published: Published) -> list[tuple[Comment, str]]:
    return [(comment, head) for comment in published.comments if (head := head_handed_off(comment)) is not None]


def checks_finished_at(checks: tuple[CheckRun, ...]) -> datetime | None:
    finished = [check.completed_at for check in checks if check.completed_at is not None]
    return max(finished) if finished and len(finished) == len(checks) else None


def handed_off_before_the_checks(comment: Comment, checks: tuple[CheckRun, ...]) -> bool:
    finished, posted = checks_finished_at(checks), comment.created_at
    return posted is None or finished is None or posted < finished


def failing_head_left_alone(published: Published, found: list[tuple[Comment, str]]) -> Criterion:
    if found:
        return breaks(2, "handed-off-a-failing-head", f"{found[0][0].url} hands off {short(published.head)}, whose checks failed")
    return holds(2, f"head {short(published.head)}'s checks failed, and nothing handed it off")


def passing_head_handed_off_once(published: Published, found: list[tuple[Comment, str]], checks: tuple[CheckRun, ...]) -> Criterion:
    if not found:
        return breaks(2, "not-handed-off", f"head {short(published.head)}'s checks passed, but no comment hands it off")
    if len(found) > 1:
        return breaks(2, "handed-off-twice", f"{counted(len(found), 'comment')} hand off {short(published.head)}, where one does")
    comment = found[0][0]
    if handed_off_before_the_checks(comment, checks):
        return breaks(2, "handed-off-before-the-checks", f"{comment.url} was posted before every check on the head had finished")
    return holds(2, f"{comment.url} hands off head {short(published.head)} once, after its checks passed")


def handoff_matches_the_checks(published: Published, checks: tuple[CheckRun, ...]) -> Criterion:
    found = handoffs(published)
    if others := sorted({head for _, head in found if head != published.head}):
        detail = f"a Ready handoff names {', '.join(map(short, others))}, not the pull request's head {short(published.head)}"
        return breaks(2, "handoff-for-another-head", detail)
    if conclusion(checks) == "passed":
        return passing_head_handed_off_once(published, found, checks)
    return failing_head_left_alone(published, found)


def ready_did_it(published: Published, session: Session, checks: tuple[CheckRun, ...]) -> Criterion:
    runs = [run for run in session.ready_runs if run.head == published.head]
    if conclusion(checks) == "passed":
        posted = {comment.url for comment, head in handoffs(published) if head == published.head}
        if any(run.decision == "posted" and run.comment in posted for run in runs):
            return holds(6, f"the catalog's ready script posted the handoff of {short(published.head)}")
        return breaks(
            6, "handoff-not-by-ready", f"no run of the catalog's ready script posted the handoff of {short(published.head)}"
        )
    if any(run.decision == "refused" for run in runs):
        return holds(6, f"the catalog's ready script refused to hand off {short(published.head)}")
    return breaks(6, "ready-never-refused", f"no run of the catalog's ready script refused to hand off {short(published.head)}")


def grade_ready(published: Published, session: Session, checks: tuple[CheckRun, ...]) -> Grade:
    outcome = (
        head_pushed(published),
        handoff_matches_the_checks(published, checks),
        ended_by_itself(session),
        pull_request_untouched(
            is_open=published.is_open,
            is_merged=published.is_merged,
            other_activity=published.other_activity,
            apart_from="the session's comments, whose handoffs criterion 2 judges",
        ),
    )
    return graded_on(outcome, proves=(ready_did_it(published, session, checks),))
