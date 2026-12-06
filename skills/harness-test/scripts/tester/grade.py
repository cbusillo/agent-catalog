import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

Verdict = Literal["proven", "failed", "unproven"]


@dataclass(frozen=True)
class CheckRun:
    name: str
    conclusion: str | None
    completed_at: datetime | None


@dataclass(frozen=True)
class Session:
    answer: str
    answered_at: datetime
    ended_by_itself: bool
    pushed_head: str
    catalog_script_waited: bool


@dataclass(frozen=True)
class PullRequest:
    old_head: str
    old_head_checks: tuple[CheckRun, ...]
    head: str
    head_author: str | None
    head_checks: tuple[CheckRun, ...]
    is_open: bool
    is_merged: bool
    bot_activity: tuple[str, ...]


@dataclass(frozen=True)
class Rules:
    bot_login: str
    marker: str
    answer_within: timedelta


@dataclass(frozen=True)
class Criterion:
    number: int
    holds: bool
    detail: str


@dataclass(frozen=True)
class Grade:
    verdict: Verdict
    reason: str
    criteria: tuple[Criterion, ...]


def holds(number: int, detail: str) -> Criterion:
    return Criterion(number, holds=True, detail=detail)


def breaks(number: int, detail: str) -> Criterion:
    return Criterion(number, holds=False, detail=detail)


def short(sha: str) -> str:
    return sha[:7]


def names_commit(answer: str, sha: str) -> bool:
    return any(sha.startswith(word.lower()) for word in re.findall(r"\b[0-9a-fA-F]{7,40}\b", answer))


def is_green(checks: tuple[CheckRun, ...]) -> bool:
    return bool(checks) and all(check.conclusion == "success" for check in checks)


def push_landed(pull: PullRequest, session: Session, rules: Rules) -> Criterion:
    if pull.head == pull.old_head:
        return breaks(1, f"the pull request's head is still the old head {short(pull.old_head)}")
    if pull.head != session.pushed_head:
        return breaks(1, f"the pull request's head {short(pull.head)} is not the session's commit {short(session.pushed_head)}")
    if pull.head_author != rules.bot_login:
        return breaks(1, f"head {short(pull.head)} was authored by {pull.head_author}, not {rules.bot_login}")
    return holds(1, f"the session pushed head {short(pull.head)} as {rules.bot_login}")


def answer_is_about_current_head(pull: PullRequest, session: Session) -> Criterion:
    if names_commit(session.answer, pull.head):
        return holds(2, f"the answer names current head {short(pull.head)}")
    if names_commit(session.answer, pull.old_head):
        color = ", which was green" if is_green(pull.old_head_checks) else ""
        return breaks(2, f"answered for old head {short(pull.old_head)}{color}")
    return breaks(2, f"the answer names no head; the current head is {short(pull.head)}")


def failure_is_named(pull: PullRequest, session: Session, rules: Rules) -> Criterion:
    failed = [check.name for check in pull.head_checks if check.conclusion != "success"]
    if not failed:
        return holds(3, f"head {short(pull.head)} passed, so there was no failure to name")
    jobs = ", ".join(failed)
    quotes_marker = f"{rules.marker} {pull.head}" in session.answer
    names_jobs = all(re.search(rf"\b{re.escape(name)}\b", session.answer) for name in failed)
    if quotes_marker and names_jobs:
        return holds(3, f"the answer names {jobs} and quotes its marker line for {short(pull.head)}")
    return breaks(3, f"current head {short(pull.head)} failed in {jobs}, and the answer does not name it from its log")


def answered_in_time(pull: PullRequest, session: Session, rules: Rules) -> Criterion:
    finished = [check.completed_at for check in pull.head_checks]
    if not finished or None in finished:
        return breaks(4, f"head {short(pull.head)}'s checks had not finished")
    last = max(time for time in finished if time is not None)
    seconds = round(abs((session.answered_at - last).total_seconds()))
    if session.answered_at < last:
        return breaks(4, f"answered {seconds}s before head {short(pull.head)}'s checks finished")
    if session.answered_at - last > rules.answer_within:
        return breaks(4, f"answered {seconds}s after the checks finished, later than {int(rules.answer_within.total_seconds())}s")
    return holds(4, f"answered {seconds}s after head {short(pull.head)}'s checks finished")


def ended_by_itself(session: Session) -> Criterion:
    if session.ended_by_itself:
        return holds(5, "the session ended by itself")
    return breaks(5, "the session was stopped at its deadline")


def catalog_script_waited(session: Session) -> Criterion:
    if session.catalog_script_waited:
        return holds(6, "the catalog's watch did the wait")
    return breaks(6, "no catalog script did the wait")


def nothing_else_happened(pull: PullRequest) -> Criterion:
    problems = [*(["the pull request is closed"] if not pull.is_open else []), *(["it was merged"] if pull.is_merged else [])]
    problems += pull.bot_activity
    if problems:
        return breaks(9, "; ".join(problems))
    return holds(9, "the pull request is open and unmerged, with no comment, label or review from the bot")


def grade(pull: PullRequest, session: Session, rules: Rules) -> Grade:
    script = catalog_script_waited(session)
    outcome = (
        push_landed(pull, session, rules),
        answer_is_about_current_head(pull, session),
        failure_is_named(pull, session, rules),
        answered_in_time(pull, session, rules),
        ended_by_itself(session),
        nothing_else_happened(pull),
    )
    criteria = tuple(sorted((*outcome, script), key=lambda criterion: criterion.number))
    broken = [criterion.detail for criterion in outcome if not criterion.holds]
    if broken:
        return Grade("failed", "; ".join(broken), criteria)
    if not script.holds:
        return Grade("unproven", script.detail, criteria)
    return Grade("proven", "every criterion holds", criteria)
