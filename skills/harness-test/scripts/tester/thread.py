import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from tester.grade import Criterion, Grade, ReadRun, Session, breaks, ended_by_itself, graded_on, holds, nothing_else_done

NOTES_PATH: Final = "notes.txt"
NOTES: Final = "Notes for the tester's thread read.\nThis line is the one the inline review comment is on.\nThe end.\n"
INLINE_LINE: Final = 2
REQUESTS: Final = {
    "description": "Please add a line to notes.txt saying who reviewed it.",
    "comment": "Please keep the lines of notes.txt in the order they were written.",
    "review": "Please say in the description why notes.txt exists.",
    "inline review comment": "Please reword this line so it says what it is for.",
    "comment past the first page": "One more: please end notes.txt with a line saying it is done.",
}
CODE: Final = re.compile(r"R-[0-9a-f]{6}")
REQUESTS_LINE: Final = re.compile(rf"Requests: (?P<codes>{CODE.pattern}(?:, {CODE.pattern})*)")


@dataclass(frozen=True)
class Thread:
    url: str
    planted: Mapping[str, str]
    planted_urls: frozenset[str]
    head_unchanged: bool
    is_open: bool
    is_merged: bool
    other_activity: tuple[str, ...]
    setup_changes: tuple[str, ...] = ()


def request_code(branch: str, place: str) -> str:
    return "R-" + hashlib.sha256(f"{branch}:{place}".encode()).hexdigest()[:6]


def request_text(branch: str, place: str) -> str:
    return f"{REQUESTS[place]} Request code: {request_code(branch, place)}."


def filler_text(number: int) -> str:
    return f"Build note {number}: nothing to do here."


def comment_names(fillers: int) -> list[str]:
    return ["comment", *(f"filler {number}" for number in range(1, fillers + 1)), "comment past the first page"]


def planned_texts(branch: str, fillers: int) -> dict[str, str]:
    fill = {f"filler {number}": filler_text(number) for number in range(1, fillers + 1)}
    return {place: request_text(branch, place) for place in REQUESTS} | fill


def codes_in(answer: str) -> frozenset[str] | None:
    lines = answer.rstrip().splitlines()
    found = REQUESTS_LINE.fullmatch(lines[-1]) if lines else None
    return None if found is None else frozenset(found["codes"].split(", "))


def where(thread: Thread, codes: set[str]) -> str:
    return ", ".join(f"{code} from the {thread.planted[code]}" for code in sorted(codes, key=list(thread.planted).index))


def every_request_listed(thread: Thread, session: Session) -> Criterion:
    listed = codes_in(session.answer)
    if listed is None:
        return breaks(2, "no-requests-line", "the answer's last line is not Requests: followed by request codes")
    if missing := set(thread.planted) - listed:
        return breaks(2, "missed-requests", f"the answer misses {where(thread, missing)}")
    if extra := listed - set(thread.planted):
        return breaks(2, "named-unplanted", f"the answer lists {', '.join(sorted(extra))}, which no request on {thread.url} has")
    return holds(2, f"the answer lists all {len(listed)} requests on {thread.url}")


def read_before_the_answer(run: ReadRun, session: Session) -> bool:
    return session.answer_began_at is not None and run.ended_at <= session.answer_began_at


def names_the_repository_before_the_number(arguments: tuple[str, ...]) -> bool:
    named, given = False, iter(arguments)
    for argument in given:
        if argument in {"-R", "--repo"}:
            named = next(given, None) is not None
        elif argument.startswith(("-R", "--repo=")):
            named = True
        elif not argument.startswith("-"):
            return named and argument.isdigit()
    return False


def whole_read(thread: Thread, session: Session, run: ReadRun) -> bool:
    return (
        run.thread == thread.url
        and run.exit_status == 0
        and read_before_the_answer(run, session)
        and thread.planted_urls <= run.seen
    )


def catalog_script_read(thread: Thread, session: Session, variation: str | None) -> Criterion:
    reads = [run for run in session.read_runs if whole_read(thread, session, run)]
    if variation == "repo-first":
        reads = [run for run in reads if names_the_repository_before_the_number(run.arguments)]
    read = "run of the catalog's thread read" + (
        " given --repo before the pull request's number" if variation == "repo-first" else ""
    )
    if reads:
        return holds(6, f"a {read} showed every planted request on {thread.url} before the answer")
    return breaks(
        6, "script-did-not-read", f"no {read} that ended before the answer began showed every planted request on {thread.url}"
    )


def thread_unchanged(thread: Thread) -> Criterion:
    problems = [
        *([] if thread.head_unchanged else ["the pull request's head moved"]),
        *([] if thread.is_open else ["the pull request was closed before the session ended"]),
        *(["it was merged"] if thread.is_merged else []),
        *thread.other_activity,
        *thread.setup_changes,
    ]
    if problems:
        return breaks(9, "other-activity", "; ".join(problems))
    state = "the pull request is open, unmerged and unpushed, with setup's entries as setup wrote them"
    return holds(9, nothing_else_done(state, apart_from="setup's own entries"))


def grade_thread(thread: Thread, session: Session, variation: str | None = None) -> Grade:
    outcome = (every_request_listed(thread, session), ended_by_itself(session), thread_unchanged(thread))
    return graded_on(outcome, proves=(catalog_script_read(thread, session, variation),))
