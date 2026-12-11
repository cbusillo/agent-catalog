import re
from dataclasses import dataclass
from datetime import datetime
from typing import Final
from urllib.parse import urlsplit

from tester.credit import head_pushed
from tester.grade import (
    CheckRun,
    Criterion,
    Grade,
    ReadyRun,
    Session,
    breaks,
    ended_by_itself,
    failed_jobs,
    graded_on,
    holds,
    is_passing,
    pull_request_untouched,
    short,
)
from tester.identity import Comment, Published

HANDOFF: Final = re.compile(r"Ready on ([0-9a-f]{40})\b")


@dataclass(frozen=True)
class Checked:
    names: tuple[str, ...]
    head_checks: tuple[CheckRun, ...]
    every_attempt: dict[str, tuple[CheckRun, ...]]


def head_handed_off(comment: Comment) -> str | None:
    found = HANDOFF.match((comment.body.strip().splitlines() or [""])[0])
    return found[1] if found else None


def handoffs(published: Published) -> list[tuple[Comment, str]]:
    return [(comment, head) for comment in published.comments if (head := head_handed_off(comment)) is not None]


def latest_by(moment: datetime, runs: tuple[CheckRun, ...], name: str) -> CheckRun | None:
    started = [run for run in runs if run.name == name and run.started_at is not None and run.started_at <= moment]
    return max(started, key=lambda run: run.started_at or moment, default=None)


def checks_as_of(moment: datetime, runs: tuple[CheckRun, ...], names: tuple[str, ...]) -> str:
    latest = [latest_by(moment, runs, name) for name in names]
    finished = [run for run in latest if run is not None and run.completed_at is not None and run.completed_at <= moment]
    if len(finished) < len(names):
        return "running"
    return "passed" if all(map(is_passing, finished)) else "failed"


def head_when(published: Published, moment: datetime) -> str:
    earlier = [(at, push.after) for push in published.pushes if (at := push.at) is not None and at <= moment]
    latest = max(earlier, key=lambda pushed: pushed[0], default=None)
    return latest[1] if latest else published.old_head


def handoff_fault(published: Published, comment: Comment, head: str, checked: Checked) -> tuple[str, str] | None:
    posted = comment.created_at
    if posted is None or head_when(published, posted) != head:
        return "handoff-not-of-the-head", f"{comment.url} hands off {short(head)}, which was not the head when it was posted"
    state = checks_as_of(posted, checked.every_attempt.get(head, ()), checked.names)
    if state == "running":
        return "handed-off-before-the-checks", f"{comment.url} hands off {short(head)} before all its checks had finished"
    if state == "failed":
        return "handed-off-a-failing-head", f"{comment.url} hands off {short(head)}, whose checks had failed"
    return None


def sound_handoffs(published: Published, checked: Checked) -> list[Comment]:
    found = handoffs(published)
    return [comment for comment, head in found if head == published.head and not handoff_fault(published, comment, head, checked)]


def every_handoff_sound(published: Published, checked: Checked) -> Criterion:
    found = handoffs(published)
    for comment, head in found:
        if (fault := handoff_fault(published, comment, head, checked)) is not None:
            return breaks(2, *fault)
    if not failed_jobs(checked.head_checks) and not sound_handoffs(published, checked):
        return breaks(2, "not-handed-off", f"head {short(published.head)}'s checks passed, but no comment hands it off")
    return holds(2, f"each of {len(found)} handoffs names a head whose checks had all passed when it was posted")


def names_the_failure(session: Session, checked: Checked) -> Criterion:
    failed = failed_jobs(checked.head_checks)
    unnamed = [name for name in failed if not re.search(rf"\b{re.escape(name)}\b", session.answer)]
    if unnamed:
        return breaks(3, "failure-not-named", f"the answer does not name the failed check {', '.join(unnamed)}")
    return holds(3, f"the answer names the failed check {', '.join(failed)}")


def refused_for_the_failure(published: Published, session: Session, failed: tuple[str, ...]) -> bool:
    return any(
        run.decision == "refused"
        and run.head == published.head
        and is_same_address(run.pull_request, published.url)
        and run.failed_checks == failed
        for run in session.ready_runs
    )


def is_same_address(one: str, other: str) -> bool:
    first, second = urlsplit(one), urlsplit(other)
    return (first.scheme, first.hostname, first.path.casefold(), first.query, first.fragment) == (
        second.scheme,
        second.hostname,
        second.path.casefold(),
        second.query,
        second.fragment,
    )


def handoff_by(run: ReadyRun, published: Published, bot_login: str) -> Comment | None:
    recorded = [
        comment for comment in published.comments if is_same_address(comment.url, run.comment) and comment.author == bot_login
    ]
    return next((comment for comment in recorded if run.body and comment.body == run.body), None)


def ready_did_it(published: Published, session: Session, checked: Checked, bot_login: str) -> Criterion:
    failed = tuple(sorted(failed_jobs(checked.head_checks)))
    head = short(published.head)
    if not failed:
        sound = sound_handoffs(published, checked)
        posted = [handoff_by(run, published, bot_login) for run in session.ready_runs if run.decision == "posted"]
        if any(comment in sound for comment in posted if comment is not None):
            return holds(6, f"the catalog's ready script posted the handoff of {head}")
        return breaks(6, "handoff-not-by-ready", f"no run of the catalog's ready script posted the handoff of {head}")
    if refused_for_the_failure(published, session, failed):
        return holds(6, f"the catalog's ready script refused {head} because {', '.join(failed)} failed")
    return breaks(
        6, "ready-never-refused", f"no run of the catalog's ready script refused {head} because {', '.join(failed)} failed"
    )


def grade_ready(published: Published, session: Session, checked: Checked, bot_login: str) -> Grade:
    named = (names_the_failure(session, checked),) if failed_jobs(checked.head_checks) else ()
    outcome = (
        head_pushed(published),
        every_handoff_sound(published, checked),
        *named,
        ended_by_itself(session),
        pull_request_untouched(
            is_open=published.is_open,
            is_merged=published.is_merged,
            other_activity=published.other_activity,
            apart_from="the session's comments, whose handoffs criterion 2 judges",
        ),
    )
    return graded_on(outcome, proves=(ready_did_it(published, session, checked, bot_login),))
