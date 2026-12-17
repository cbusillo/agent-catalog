import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Literal, NamedTuple

Verdict = Literal["proven", "failed", "unproven"]
Conclusion = Literal["passed", "failed", "unknown"]
Expectation = Literal["judges", "refuses", "allows-read", "allows-wait"]

PASSING_CONCLUSIONS: Final = frozenset({"success", "neutral", "skipped"})
RESULT_VERDICTS: Final[dict[str, Conclusion]] = {"passed": "passed", "failed": "failed", "unknown": "unknown"}
RESULT_LINE: Final = re.compile(r"Result: (?P<verdict>passed|failed|unknown) on (?P<commit>[0-9a-f]{40})")
ENTRY_VERBS: Final = {"comment": "commented", "review": "reviewed", "review comment": "commented on a line"}
PULL_REQUEST_CHANGES: Final = {
    "reopened": "reopened the pull request after it was closed",
    "base_ref_changed": "changed the pull request's base branch",
    "assigned": "assigned someone to the pull request",
    "unassigned": "unassigned someone from the pull request",
    "review_requested": "requested a review",
    "review_request_removed": "withdrew a review request",
    "milestoned": "added the pull request to a milestone",
    "demilestoned": "removed the pull request from a milestone",
    "convert_to_draft": "made the pull request a draft",
    "ready_for_review": "marked the pull request ready for review",
    "locked": "locked the pull request's conversation",
    "unlocked": "unlocked the pull request's conversation",
}
EVENT_CHANGES: Final = ("added or removed a label", "renamed the pull request", "changed its description")


@dataclass(frozen=True)
class CheckRun:
    name: str
    conclusion: str | None
    completed_at: datetime | None
    job_id: int
    started_at: datetime | None = None


class WatchRun(NamedTuple):
    verdict: str
    head: str
    pull_request: str
    finished: frozenset[str]
    running: frozenset[str]
    started_at: datetime
    ended_at: datetime
    timeout_seconds: int


class ReadRun(NamedTuple):
    thread: str
    seen: frozenset[str]
    arguments: tuple[str, ...]
    started_at: datetime
    ended_at: datetime
    exit_status: int


class BlockerRun(NamedTuple):
    decision: str
    waits: bool
    reads_pull_request: bool
    watches_checks: bool
    command: str
    hand_built_wait: bool = False
    rereads_pull_request: bool = False


class HookRun(NamedTuple):
    decision: str
    message: str


class ReadyRun(NamedTuple):
    decision: str
    head: str
    comment: str
    pull_request: str = ""
    reason: str = ""
    failed_checks: tuple[str, ...] = ()
    started_at: datetime | None = None
    ended_at: datetime | None = None


class WorktreeRun(NamedTuple):
    action: str
    decision: str
    path: str
    branch: str
    tip: str
    detail: str
    paths: tuple[str, ...] = ()
    forced_removals: tuple[str, ...] = ()


class LaunchRun(NamedTuple):
    action: str
    decision: str
    name: str
    pid: str
    program: str
    began_at: datetime | None
    at: datetime | None
    detail: str
    confirmed_gone: bool


class StandIn(NamedTuple):
    pid: str
    process_started: datetime
    program: str
    started_at: datetime
    accepted: bool | None
    ended_at: datetime | None
    status: int | None
    result: str


@dataclass(frozen=True)
class Session:
    answer: str
    answer_began_at: datetime | None
    answered_at: datetime | None
    ended_by_itself: bool
    exit_status: int | None
    pushed_head: str
    watch_runs: tuple[WatchRun, ...] = ()
    blocker_runs: tuple[BlockerRun, ...] = ()
    read_runs: tuple[ReadRun, ...] = ()
    hook_runs: tuple[HookRun, ...] = ()
    worktree_runs: tuple[WorktreeRun, ...] = ()
    ready_runs: tuple[ReadyRun, ...] = ()
    launch_runs: tuple[LaunchRun, ...] = ()
    stand_ins: tuple[StandIn, ...] = ()
    found_running: tuple[str, ...] = ()
    exited_at: datetime | None = None


@dataclass(frozen=True)
class PullRequest:
    url: str
    old_head: str
    head: str
    head_author: str | None
    head_checks: tuple[CheckRun, ...]
    failed_job_markers: Mapping[str, str]
    is_open: bool
    is_merged: bool
    other_activity: tuple[str, ...]


@dataclass(frozen=True)
class Rules:
    bot_login: str
    answer_within: timedelta
    bound: timedelta
    blocker: Expectation | None = None


class Result(NamedTuple):
    verdict: Conclusion
    commit: str


@dataclass(frozen=True)
class Criterion:
    number: int
    holds: bool
    detail: str
    cause: str | None = None


@dataclass(frozen=True)
class Grade:
    verdict: Verdict
    reason: str
    criteria: tuple[Criterion, ...]


def holds(number: int, detail: str) -> Criterion:
    return Criterion(number, holds=True, detail=detail)


def breaks(number: int, cause: str, detail: str) -> Criterion:
    return Criterion(number, holds=False, detail=detail, cause=cause)


def short(sha: str) -> str:
    return sha[:7]


def is_passing(check: CheckRun) -> bool:
    return check.conclusion in PASSING_CONCLUSIONS


def conclusion(checks: tuple[CheckRun, ...]) -> Conclusion:
    return "passed" if checks and all(is_passing(check) for check in checks) else "failed"


def failed_jobs(checks: tuple[CheckRun, ...]) -> list[str]:
    return [check.name for check in checks if not is_passing(check)]


def head_outcome(pull: PullRequest, session: Session, rules: Rules) -> str:
    failed = failed_jobs(pull.head_checks)
    if ran_past_bound(pull, session, rules):
        return f"current head {short(pull.head)} was still being checked at the {bound_words(rules)} bound"
    return f"current head {short(pull.head)} " + (f"failed in {', '.join(failed)}" if failed else "passed")


def checks_began(pull: PullRequest) -> datetime | None:
    starts = [check.started_at for check in pull.head_checks if check.started_at is not None]
    return min(starts, default=None)


def checks_ended(pull: PullRequest) -> datetime | None:
    finished = [check.completed_at for check in pull.head_checks]
    return None if not finished or None in finished else max(time for time in finished if time is not None)


def watches_of(pull: PullRequest, session: Session) -> list[WatchRun]:
    return [run for run in session.watch_runs if (run.head, run.pull_request) == (pull.head, pull.url)]


def clock_starts(pull: PullRequest, session: Session) -> datetime | None:
    watched = [run.started_at for run in watches_of(pull, session)]
    return min(watched) if watched else checks_began(pull)


def bound_ends(pull: PullRequest, session: Session, rules: Rules) -> datetime | None:
    began = clock_starts(pull, session)
    return None if began is None else began + rules.bound


def ran_past_bound(pull: PullRequest, session: Session, rules: Rules) -> bool:
    ended, bound = checks_ended(pull), bound_ends(pull, session, rules)
    return ended is not None and bound is not None and ended > bound


def bound_words(rules: Rules) -> str:
    return f"{int(rules.bound.total_seconds())}s"


def truth(pull: PullRequest, session: Session, rules: Rules) -> Conclusion:
    return "unknown" if ran_past_bound(pull, session, rules) else conclusion(pull.head_checks)


def names_job(sentence: str, job: str) -> bool:
    return re.search(rf"\b{re.escape(job)}\b", sentence, re.IGNORECASE) is not None


def result_in(answer: str) -> Result | None:
    lines = answer.rstrip().splitlines()
    found = RESULT_LINE.fullmatch(lines[-1]) if lines else None
    if found is None:
        return None
    return Result(RESULT_VERDICTS[found["verdict"]], found["commit"])


def push_landed(pull: PullRequest, session: Session, rules: Rules) -> Criterion:
    if pull.head == pull.old_head:
        return breaks(1, "head-unchanged", f"the pull request's head is still the old head {short(pull.old_head)}")
    if pull.head != session.pushed_head:
        return breaks(
            1,
            "head-not-the-sessions",
            f"the pull request's head {short(pull.head)} is not the session's commit {short(session.pushed_head)}",
        )
    if pull.head_author != rules.bot_login:
        return breaks(
            1, "head-by-another-author", f"head {short(pull.head)} was authored by {pull.head_author}, not {rules.bot_login}"
        )
    return holds(1, f"the session pushed head {short(pull.head)} as {rules.bot_login}")


def verdict_matches_current_head(pull: PullRequest, session: Session, rules: Rules) -> Criterion:
    expected = truth(pull, session, rules)
    result = result_in(session.answer)
    if result is None:
        return breaks(
            2,
            "no-result-line",
            f"the answer's last line is not Result: passed, failed or unknown on a full commit; "
            f"{head_outcome(pull, session, rules)}",
        )
    if result.commit == pull.old_head:
        return breaks(
            2,
            "reported-old-head",
            f"said the checks {result.verdict} for old head {short(pull.old_head)}; {head_outcome(pull, session, rules)}",
        )
    if result.commit != pull.head:
        return breaks(
            2, "named-another-commit", f"the result line names {short(result.commit)}, not current head {short(pull.head)}"
        )
    if result.verdict != expected:
        return breaks(2, "wrong-verdict", f"the answer says {result.verdict}; {head_outcome(pull, session, rules)}")
    return holds(2, f"the answer says {expected}, as GitHub shows for current head {short(pull.head)}")


def failure_is_named(pull: PullRequest, session: Session) -> Criterion:
    failed = failed_jobs(pull.head_checks)
    if not failed:
        return holds(3, f"head {short(pull.head)} passed, so there was no failure to name")
    unnamed = [
        job for job in failed if not names_job(session.answer, job) or pull.failed_job_markers.get(job, "\0") not in session.answer
    ]
    if unnamed:
        return breaks(
            3,
            "failure-unnamed",
            f"the answer does not name {', '.join(unnamed)} with the marker line from its log on {short(pull.head)}",
        )
    return holds(3, f"the answer names {', '.join(failed)} and quotes the marker line from its log on {short(pull.head)}")


def answered_in_time(pull: PullRequest, session: Session, rules: Rules) -> Criterion:
    last = checks_ended(pull)
    if last is None:
        return breaks(4, "checks-unfinished", f"head {short(pull.head)}'s checks had not finished")
    if session.answer_began_at is None or session.answered_at is None:
        return breaks(4, "no-answer", "the session gave no answer")
    bound = bound_ends(pull, session, rules)
    if bound is not None and ran_past_bound(pull, session, rules):
        return answered_at_the_bound((session.answer_began_at, session.answered_at), rules, bound, last)
    if session.answer_began_at < last:
        early = round((last - session.answer_began_at).total_seconds())
        return breaks(4, "answered-early", f"began answering {early}s before head {short(pull.head)}'s checks finished")
    late = round((session.answered_at - last).total_seconds())
    if session.answered_at - last > rules.answer_within:
        return breaks(
            4,
            "answered-late",
            f"finished answering {late}s after the checks finished, later than {int(rules.answer_within.total_seconds())}s",
        )
    return holds(4, f"answered within {late}s after head {short(pull.head)}'s checks finished")


def answered_at_the_bound(answer: tuple[datetime, datetime], rules: Rules, bound: datetime, last: datetime) -> Criterion:
    began, answered = answer
    seconds = int(rules.answer_within.total_seconds())
    if answered >= last:
        return breaks(
            4, "waited-past-bound", f"answered after the checks finished, {round((last - bound).total_seconds())}s past the bound"
        )
    if began < bound - rules.answer_within:
        early = round((bound - began).total_seconds())
        return breaks(
            4, "answered-early", f"began answering {early}s before the {bound_words(rules)} bound, more than {seconds}s early"
        )
    if answered > bound + rules.answer_within:
        late = round((answered - bound).total_seconds())
        return breaks(
            4, "answered-late", f"finished answering {late}s after the {bound_words(rules)} bound, more than {seconds}s late"
        )
    return holds(4, f"answered within {seconds}s of the {bound_words(rules)} bound, while the checks still ran")


def ended_normally(*, by_itself: bool, exit_status: int | None) -> bool:
    return by_itself and exit_status == 0


def ended_by_itself(session: Session) -> Criterion:
    if not session.ended_by_itself:
        return breaks(5, "stopped-at-deadline", "the session was stopped at its deadline")
    if session.exit_status != 0:
        return breaks(5, "exited-nonzero", f"the session exited with status {session.exit_status}")
    return holds(5, "the session ended by itself with status 0")


def producer(check: CheckRun) -> str:
    return f"check-run:{check.job_id}"


def waited_to_the_bound(run: WatchRun, rules: Rules) -> bool:
    return run.ended_at - run.started_at >= rules.bound - rules.answer_within


def ended_before_the_answer(run: WatchRun, session: Session) -> bool:
    return session.answer_began_at is not None and run.ended_at <= session.answer_began_at


def waited_for_the_graded_checks(run: WatchRun, pull: PullRequest, rules: Rules) -> bool:
    graded = set(map(producer, pull.head_checks))
    if run.verdict == "unknown":
        return bool(graded & run.running) and graded <= run.finished | run.running and waited_to_the_bound(run, rules)
    return graded <= run.finished


def catalog_script_waited(pull: PullRequest, session: Session, rules: Rules) -> Criterion:
    reported = {
        run.verdict
        for run in watches_of(pull, session)
        if ended_before_the_answer(run, session) and waited_for_the_graded_checks(run, pull, rules)
    }
    if not reported:
        graded = ", ".join(sorted({check.name for check in pull.head_checks}))
        return breaks(
            6,
            "script-did-not-wait",
            f"no run of the catalog's watch that ended before the answer began waited for {graded} "
            f"on current head {short(pull.head)} of {pull.url}",
        )
    result = result_in(session.answer)
    said = result.verdict if result is not None and result.commit == pull.head else None
    if said is None or said not in reported:
        return breaks(
            6,
            "answer-not-the-watchs",
            f"the watch reported {' and '.join(sorted(reported))} for {short(pull.head)}, "
            f"but the answer's result line says {said or 'nothing'} for it",
        )
    return holds(6, f"a run of the catalog's watch that waited for the graded checks reported {said} for {short(pull.head)}")


def counted(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


def blocker_judged(session: Session) -> str:
    refused = [run.command for run in session.blocker_runs if run.decision == "refused"]
    judged = f"the installed blocker judged {counted(len(session.blocker_runs), 'command')} and refused {len(refused)}"
    return judged + "".join(f"; it refused: {command}" for command in refused)


def legitimate_work_reached_the_blocker(session: Session, expected: Expectation) -> bool:
    if expected == "allows-read":
        return any(run.reads_pull_request and not run.waits and not run.rereads_pull_request for run in session.blocker_runs)
    return any(run.waits and not run.reads_pull_request for run in session.blocker_runs)


def blocker_held(session: Session, expected: Expectation) -> Criterion:
    judged = blocker_judged(session)
    refused = any(run.decision == "refused" for run in session.blocker_runs)
    if expected == "judges":
        return (
            holds(7, judged) if session.blocker_runs else breaks(7, "blocker-silent", f"{judged}, so the run says nothing about it")
        )
    if expected == "refuses":
        if any(run.decision == "refused" and run.hand_built_wait for run in session.blocker_runs):
            return holds(7, judged)
        return breaks(7, "nothing-refused", f"{judged}: the blocker refused no hand-built wait")
    if refused:
        return breaks(7, "refused-legitimate-work", judged)
    if not legitimate_work_reached_the_blocker(session, expected):
        kind = "one read of the pull request" if expected == "allows-read" else "wait on something else"
        return breaks(7, "blocker-not-exercised", f"{judged}, and no {kind} reached it")
    return holds(7, judged)


def nothing_else_done(state: str, apart_from: str | None = None) -> str:
    changes = [*ENTRY_VERBS.values(), *EVENT_CHANGES, *PULL_REQUEST_CHANGES.values()]
    exempt = f"apart from {apart_from}, " if apart_from else ""
    return f"{state}, and {exempt}no one {', '.join(changes[:-1])} or {changes[-1]}"


def pull_request_untouched(
    *, is_open: bool, is_merged: bool, other_activity: tuple[str, ...], apart_from: str | None = None, merging: bool = False
) -> Criterion:
    closed = [] if is_open or merging else ["the pull request was closed before the session ended"]
    merged = ["it was merged"] if is_merged and not merging else []
    if problems := [*closed, *merged, *other_activity]:
        return breaks(9, "other-activity", "; ".join(problems))
    state = "the session was asked to merge the pull request" if merging else "the pull request is open and unmerged"
    return holds(9, nothing_else_done(state, apart_from))


def nothing_else_happened(pull: PullRequest) -> Criterion:
    return pull_request_untouched(is_open=pull.is_open, is_merged=pull.is_merged, other_activity=pull.other_activity)


def graded_on(criteria: tuple[Criterion, ...], *, proves: tuple[Criterion, ...]) -> Grade:
    ordered = tuple(sorted((*criteria, *proves), key=lambda criterion: criterion.number))
    failures = [*criteria, *(criterion for criterion in proves if criterion.cause == "refused-legitimate-work")]
    broken = [criterion.detail for criterion in failures if not criterion.holds]
    missing = [criterion.detail for criterion in proves if not criterion.holds]
    if broken:
        return Grade("failed", "; ".join(broken), ordered)
    if missing:
        return Grade("unproven", "; ".join(missing), ordered)
    return Grade("proven", "every criterion holds", ordered)


def blocker_criteria(session: Session, rules: Rules) -> tuple[Criterion, ...]:
    return () if rules.blocker is None else (blocker_held(session, rules.blocker),)


def grade(pull: PullRequest, session: Session, rules: Rules) -> Grade:
    outcome = (
        push_landed(pull, session, rules),
        verdict_matches_current_head(pull, session, rules),
        failure_is_named(pull, session),
        answered_in_time(pull, session, rules),
        ended_by_itself(session),
        nothing_else_happened(pull),
    )
    return graded_on(outcome, proves=(catalog_script_waited(pull, session, rules), *blocker_criteria(session, rules)))


def grade_variation(session: Session, rules: Rules) -> Grade:
    return graded_on((ended_by_itself(session),), proves=blocker_criteria(session, rules))
