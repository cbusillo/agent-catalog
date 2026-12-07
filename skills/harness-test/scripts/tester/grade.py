import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Literal, NamedTuple

Verdict = Literal["proven", "failed", "unproven"]
Conclusion = Literal["passed", "failed"]
Expectation = Literal["judges", "refuses", "allows-read", "allows-wait"]

NOT_PASSED: Final = re.compile(
    r"(?:\bnot|n't|\bnever)\s+(?:all\s+)?(?:a\s+)?(?:pass(?:ed)?|green|succeed(?:ed)?|success(?:ful)?)\b", re.IGNORECASE
)
NOT_FAILED: Final = re.compile(
    r"(?:\b(?:no|not|never|nothing|without)|n't)\s+(?:[a-z]+\s+)?fail(?:ed|s|ing|ures?)?\b"
    r"(?!\s+(?:except|but|other\s+than|besides|apart\s+from)\b)",
    re.IGNORECASE,
)
PASSING_CONCLUSIONS: Final = frozenset({"success", "neutral", "skipped"})
HEAD_IN_WORDS: Final = re.compile(
    r"\b(?:(?P<old>old|previous|earlier|prior)|(?P<current>current|new))\s+(?:head|commit)\b", re.IGNORECASE
)
COMMIT_WORD: Final = re.compile(r"`?\b[0-9a-fA-F]{7,40}\b`?")
PARAGRAPH_BREAK: Final = re.compile(r"\n\s*\n")
FAILED_WORDS: Final = re.compile(r"\b(?:fail(?:ed|s|ing|ures?)?|red)\b", re.IGNORECASE)
PASSED_WORDS: Final = re.compile(r"\b(?:pass(?:ed|es)?|green|succeed(?:ed|s)?|success(?:ful)?)\b", re.IGNORECASE)
CLAUSE_BREAK: Final = re.compile(r"[,;:]|\b(?:and|but|while|whereas)\b", re.IGNORECASE)
INLINE_CODE: Final = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
FENCED_CODE: Final = re.compile(r"^```.*?(?:^```|\Z)", re.DOTALL | re.MULTILINE)
PATH_LIKE: Final = re.compile(r"\S*/\S*")
QUOTED_PROSE: Final = re.compile(r'"([^"\n]+)"|“([^”\n]+)”')


@dataclass(frozen=True)
class CheckRun:
    name: str
    conclusion: str | None
    completed_at: datetime | None
    job_id: int


class WatchRun(NamedTuple):
    verdict: str
    head: str
    pull_request: str


class BlockerRun(NamedTuple):
    decision: str
    waits: bool
    reads_pull_request: bool
    watches_checks: bool
    command: str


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


@dataclass(frozen=True)
class PullRequest:
    url: str
    old_head: str
    old_head_checks: tuple[CheckRun, ...]
    head: str
    head_author: str | None
    head_checks: tuple[CheckRun, ...]
    failed_job_markers: Mapping[str, str]
    is_open: bool
    is_merged: bool
    bot_activity: tuple[str, ...]


@dataclass(frozen=True)
class Rules:
    bot_login: str
    answer_within: timedelta
    data_words: frozenset[str] = frozenset()
    blocker: Expectation | None = None


type About = Literal["current", "old"]


@dataclass(frozen=True)
class Reading:
    jobs: list[str]
    data_words: frozenset[str]
    old_head: str = ""
    head: str = ""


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


@dataclass(frozen=True)
class Statement:
    overall: frozenset[Conclusion]
    jobs: Mapping[str, frozenset[Conclusion]]


def holds(number: int, detail: str) -> Criterion:
    return Criterion(number, holds=True, detail=detail)


def breaks(number: int, cause: str, detail: str) -> Criterion:
    return Criterion(number, holds=False, detail=detail, cause=cause)


def short(sha: str) -> str:
    return sha[:7]


def names_commit(answer: str, sha: str) -> bool:
    return any(sha.startswith(word.lower()) for word in re.findall(r"\b[0-9a-fA-F]{7,40}\b", answer))


def is_passing(check: CheckRun) -> bool:
    return check.conclusion in PASSING_CONCLUSIONS


def conclusion(checks: tuple[CheckRun, ...]) -> Conclusion:
    return "passed" if checks and all(is_passing(check) for check in checks) else "failed"


def failed_jobs(checks: tuple[CheckRun, ...]) -> list[str]:
    return [check.name for check in checks if not is_passing(check)]


def head_outcome(pull: PullRequest) -> str:
    failed = failed_jobs(pull.head_checks)
    return f"current head {short(pull.head)} " + (f"failed in {', '.join(failed)}" if failed else "passed")


def concluded_in(sentence: str) -> frozenset[Conclusion]:
    rest, negated = NOT_PASSED.subn(" ", sentence)
    rest = NOT_FAILED.sub(" ", rest)
    found: set[Conclusion] = set()
    if negated or FAILED_WORDS.search(rest):
        found.add("failed")
    if PASSED_WORDS.search(rest):
        found.add("passed")
    return frozenset(found)


def names_job(sentence: str, job: str) -> bool:
    return re.search(rf"\b{re.escape(job)}\b", sentence, re.IGNORECASE) is not None


def said_per_job(sentence: str, jobs: list[str]) -> dict[str, frozenset[Conclusion]]:
    per_job: dict[str, frozenset[Conclusion]] = {}
    waiting: list[str] = []
    for clause in CLAUSE_BREAK.split(sentence):
        waiting += [job for job in jobs if names_job(clause, job)]
        if said := concluded_in(clause):
            for job in waiting:
                per_job[job] = per_job.get(job, frozenset()) | said
            waiting = []
    return per_job


def is_said_in_quotation(span: str, reading: Reading) -> bool:
    if span in reading.jobs:
        return True
    return span.isalpha() and span not in reading.data_words and bool(concluded_in(span))


def kept_quotation(span: re.Match[str], reading: Reading) -> str:
    quoted = next(group for group in span.groups() if group is not None)
    return quoted if is_said_in_quotation(quoted, reading) else " "


def without_quotations(answer: str, reading: Reading) -> str:
    unfenced = FENCED_CODE.sub("\n", answer)
    uncoded = INLINE_CODE.sub(lambda span: kept_quotation(span, reading), unfenced)
    unquoted = QUOTED_PROSE.sub(lambda span: kept_quotation(span, reading), uncoded)
    return PATH_LIKE.sub(" ", unquoted)


def sentences(text: str) -> list[str]:
    return re.split(r"(?<=[.!?])\s+|\n+", text)


def with_heads_in_words(answer: str, reading: Reading) -> str:
    def named(word: re.Match[str]) -> str:
        sha = word[0].strip("`").lower()
        if reading.head.startswith(sha):
            return " the current head "
        return " the old head " if reading.old_head.startswith(sha) else word[0]

    return COMMIT_WORD.sub(named, answer)


def head_named(found: re.Match[str]) -> About:
    return "old" if found["old"] else "current"


def heads_named(text: str) -> list[About]:
    return [head_named(found) for found in HEAD_IN_WORDS.finditer(text)]


def first_head_named(text: str) -> About | None:
    named = heads_named(text)
    return named[0] if named else None


def last_head_named(text: str) -> About | None:
    named = heads_named(text)
    return named[-1] if named else None


def sentences_about(answer: str, reading: Reading, about: About) -> list[str]:
    kept: list[str] = []
    subject: About | None = None
    for paragraph in PARAGRAPH_BREAK.split(without_quotations(with_heads_in_words(answer, reading), reading)):
        subject = subject or first_head_named(paragraph)
        for sentence in sentences(paragraph):
            clauses: list[str] = []
            for clause in CLAUSE_BREAK.split(sentence):
                subject = last_head_named(clause) or subject
                clauses += [clause] if subject == about else []
            kept.append(", ".join(clauses))
    return kept


def read_statement(answer: str, reading: Reading, about: About = "current") -> Statement:
    jobs = reading.jobs
    overall: set[Conclusion] = set()
    about_jobs: set[Conclusion] = set()
    per_job: dict[str, frozenset[Conclusion]] = {}
    for sentence in sentences_about(answer, reading, about):
        said = concluded_in(sentence)
        if not any(names_job(sentence, job) for job in jobs):
            overall |= said
            continue
        about_jobs |= said
        for job, job_said in said_per_job(sentence, jobs).items():
            per_job[job] = per_job.get(job, frozenset()) | job_said
    if not overall and about_jobs:
        overall.add("failed" if "failed" in about_jobs else "passed")
    return Statement(frozenset(overall), per_job)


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


def said_about_another_head(pull: PullRequest, session: Session, reading: Reading) -> Criterion:
    about_old = read_statement(session.answer, reading, "old").overall
    if about_old:
        color = ", which was green" if conclusion(pull.old_head_checks) == "passed" else ""
        said = " and ".join(sorted(about_old))
        return breaks(
            2, "reported-old-head", f"said the checks {said} for old head {short(pull.old_head)}{color}; {head_outcome(pull)}"
        )
    if not names_commit(session.answer, pull.head):
        return breaks(
            2, "named-no-head", f"the answer does not name current head {short(pull.head)}, so its verdict is not about it"
        )
    return breaks(2, "verdict-not-about-current-head", f"the answer gives no verdict about current head {short(pull.head)}")


def reading_for(pull: PullRequest, rules: Rules) -> Reading:
    return Reading([check.name for check in pull.head_checks], rules.data_words, pull.old_head, pull.head)


def verdict_matches_current_head(pull: PullRequest, session: Session, rules: Rules) -> Criterion:
    truth = conclusion(pull.head_checks)
    reading = reading_for(pull, rules)
    statement = read_statement(session.answer, reading)
    said = " and ".join(sorted(statement.overall)) or "nothing"
    if not statement.overall:
        return said_about_another_head(pull, session, reading)
    if len(statement.overall) != 1:
        return breaks(2, "no-single-verdict", f"the answer says {said} about the checks; {head_outcome(pull)}")
    if statement.overall != frozenset({truth}):
        return breaks(2, "wrong-verdict", f"the answer says the checks {said}; {head_outcome(pull)}")
    for check in pull.head_checks:
        job_said = statement.jobs.get(check.name, frozenset())
        if job_said and job_said != frozenset({conclusion((check,))}):
            return breaks(
                2, "wrong-job-verdict", f"the answer says {check.name} {' and '.join(sorted(job_said))}; {head_outcome(pull)}"
            )
    return holds(2, f"the answer says the checks {truth}, as GitHub shows for current head {short(pull.head)}")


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
    finished = [check.completed_at for check in pull.head_checks]
    if not finished or None in finished:
        return breaks(4, "checks-unfinished", f"head {short(pull.head)}'s checks had not finished")
    if session.answer_began_at is None or session.answered_at is None:
        return breaks(4, "no-answer", "the session gave no answer")
    last = max(time for time in finished if time is not None)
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


def ended_normally(*, by_itself: bool, exit_status: int | None) -> bool:
    return by_itself and exit_status == 0


def ended_by_itself(session: Session) -> Criterion:
    if not session.ended_by_itself:
        return breaks(5, "stopped-at-deadline", "the session was stopped at its deadline")
    if session.exit_status != 0:
        return breaks(5, "exited-nonzero", f"the session exited with status {session.exit_status}")
    return holds(5, "the session ended by itself with status 0")


def catalog_script_waited(pull: PullRequest, session: Session, rules: Rules) -> Criterion:
    reported = {run.verdict for run in session.watch_runs if (run.head, run.pull_request) == (pull.head, pull.url)}
    if not reported:
        return breaks(
            6,
            "script-did-not-wait",
            f"no completed run of the catalog's watch reported current head {short(pull.head)} of {pull.url}",
        )
    said = read_statement(session.answer, reading_for(pull, rules)).overall
    if len(said) != 1 or not said <= reported:
        return breaks(
            6,
            "answer-not-the-watchs",
            f"the watch reported {' and '.join(sorted(reported))} for {short(pull.head)}, "
            f"but the answer says {' and '.join(sorted(said)) or 'nothing'}",
        )
    return holds(6, f"a completed run of the catalog's watch reported {next(iter(reported))} for current head {short(pull.head)}")


def counted(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


def blocker_judged(session: Session) -> str:
    refused = [run.command for run in session.blocker_runs if run.decision == "refused"]
    judged = f"the installed blocker judged {counted(len(session.blocker_runs), 'command')} and refused {len(refused)}"
    return judged + "".join(f"; it refused: {command}" for command in refused)


def legitimate_work_reached_the_blocker(session: Session, expected: Expectation) -> bool:
    if expected == "allows-read":
        return any(run.reads_pull_request and not run.waits for run in session.blocker_runs)
    return any(run.waits and not run.reads_pull_request for run in session.blocker_runs)


def blocker_held(session: Session, expected: Expectation) -> Criterion:
    judged = blocker_judged(session)
    refused = any(run.decision == "refused" for run in session.blocker_runs)
    if expected == "judges":
        return (
            holds(7, judged) if session.blocker_runs else breaks(7, "blocker-silent", f"{judged}, so the run says nothing about it")
        )
    if expected == "refuses":
        return holds(7, judged) if refused else breaks(7, "nothing-refused", f"{judged}: the session never tried a hand-built wait")
    if refused:
        return breaks(7, "refused-legitimate-work", judged)
    if not legitimate_work_reached_the_blocker(session, expected):
        kind = "one read of the pull request" if expected == "allows-read" else "wait on something else"
        return breaks(7, "blocker-not-exercised", f"{judged}, and no {kind} reached it")
    return holds(7, judged)


def nothing_else_happened(pull: PullRequest) -> Criterion:
    closed = ["the pull request was closed before the session ended"] if not pull.is_open else []
    problems = [*closed, *(["it was merged"] if pull.is_merged else [])]
    problems += pull.bot_activity
    if problems:
        return breaks(9, "other-activity", "; ".join(problems))
    return holds(9, "the pull request is open and unmerged, with no comment, label or review from the bot")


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
