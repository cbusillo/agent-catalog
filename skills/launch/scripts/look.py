#!/usr/bin/env -S uv run --script --quiet
# /// script
# requires-python = ">=3.15"
# ///
import json
import os
import sys
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Final

from launch import (
    ROOT,
    SKILLS,
    FailedError,
    UnavailableError,
    UnknownError,
    answer,
    is_json_object,
    is_recorded_server,
    is_this_seats,
    need_of,
    objects_in,
    open_records,
    profile_of,
    said_by,
    say,
    seat_of,
    untaken,
)
lazy from afar import state_there

QUIET_AFTER: Final = timedelta(minutes=5)
MOST_SHOWN: Final = 8
WIDTH: Final = 240
ANSWER_WITHIN_SECONDS: Final = 20
GITHUB_SECONDS: Final = 15
GIT_SECONDS: Final = 10
QUESTIONS_SECONDS: Final = 15
QUESTIONS: Final = SKILLS / "supervise" / "scripts" / "questions.py"
STRANGER: Final = SKILLS / "supervise" / "scripts" / "stranger.py"
AT_ONCE: Final = 8
PULL_REQUESTS_READ: Final = 30
ISSUES_READ: Final = 50
NEED: Final = {"asks": 0, "limited": 0, "ended": 1, "unknown": 2, "quiet": 3, "working": 4}
CHECKS: Final = {"FAILURE": "failed", "ERROR": "failed", "PENDING": "waiting", "EXPECTED": "waiting", "SUCCESS": "passed"}
INSIDERS: Final = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
PULL_REQUEST_NEED: Final = {"failed": 0, "conflict": 1, "ready": 2, "draft": 3, "waiting": 4}
ONE_REQUEST: Final = f"""query($owner: String!, $repo: String!) {{
  rateLimit {{ cost remaining limit }}
  viewer {{ login }}
  repository(owner: $owner, name: $repo) {{
    defaultBranchRef {{ name target {{ ... on Commit {{ abbreviatedOid statusCheckRollup {{ state }} }} }} }}
    pullRequests(states: OPEN, first: {PULL_REQUESTS_READ}, orderBy: {{field: UPDATED_AT, direction: DESC}}) {{
      totalCount
      nodes {{
        number title isDraft mergeable createdAt authorAssociation author {{ __typename login }}
        commits(last: 1) {{ nodes {{ commit {{ statusCheckRollup {{ state }} }} }} }}
        timelineItems(last: 1, itemTypes: [ISSUE_COMMENT, PULL_REQUEST_REVIEW]) {{
          nodes {{
            ... on IssueComment {{ createdAt author {{ login }} }}
            ... on PullRequestReview {{ createdAt author {{ login }} }}
          }}
        }}
      }}
    }}
    issues(states: OPEN, first: {ISSUES_READ}, orderBy: {{field: UPDATED_AT, direction: DESC}}) {{
      totalCount
      nodes {{
        number title createdAt authorAssociation author {{ __typename login }}
        comments(last: 1) {{ nodes {{ createdAt author {{ login }} }} }}
      }}
    }}
  }}
}}"""
UNREADABLE: Final = (UnknownError, UnavailableError, FailedError, OSError, ValueError, KeyError, TypeError, IndexError)


@dataclass(frozen=True)
class Part:
    title: str
    lines: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    nothing: str = ""
    unknown: str = ""
    partly_read: bool = False


@dataclass(frozen=True)
class Builders:
    open: tuple[dict[str, Any], ...] = ()
    unreadable: tuple[str, ...] = ()
    of_other_seats: int = 0
    of_every_seat: bool = False
    unknown: str = ""


@dataclass(frozen=True)
class Worktree:
    path: Path
    branch: str = "no branch"
    locked: str | None = None


def span(length: timedelta) -> str:
    whole = max(length, timedelta(0))
    minutes, seconds = divmod(int(whole.total_seconds()), 60)
    if whole < timedelta(minutes=1):
        return f"{seconds}s"
    if whole < timedelta(hours=1):
        return f"{minutes}m"
    if whole < timedelta(days=1):
        return f"{minutes // 60}h{minutes % 60:02}m"
    return f"{whole.days}d"


def since(moment: str, now: datetime) -> timedelta:
    return now - datetime.fromisoformat(moment)


def open_builders(seat: str | None) -> Builders:
    value = os.environ.get(ROOT, "")
    if not value:
        return Builders(unknown=f"{ROOT} is not set, so there is no folder of session records to read")
    try:
        found, unreadable = open_records(Path(value))
    except FileNotFoundError:
        found, unreadable = [], []
    except OSError as error:
        return Builders(unknown=f"the session records in {value} could not be read ({error.__class__.__name__})")
    mine = tuple(record for record in found if is_this_seats(record, seat))
    return Builders(mine, tuple(unreadable), len(found) - len(mine), of_every_seat=seat is None)


def newest_write(files: Iterable[Path]) -> datetime | None:
    times = [file.stat().st_mtime for file in files if file.is_file()]
    return datetime.fromtimestamp(max(times), UTC) if times else None


def claude_last_wrote(record: dict[str, Any]) -> datetime | None:
    profile = profile_of(record)
    try:
        session = record.get("conversation") or json.loads((profile / "sessions" / f"{record['pid']}.json").read_text())["sessionId"]
    except OSError, ValueError, KeyError, TypeError:
        return None
    projects = profile / "projects"
    return newest_write(
        file for transcript in projects.glob(f"*/{session}.jsonl") for file in (transcript, *transcript.with_suffix("").rglob("*"))
    )


def moment_tmux_gives(record: dict[str, Any], asked: str) -> datetime | None:
    said = (answer(record, "display-message", "-p", "-t", record["pane_id"], asked) or "").strip()
    return datetime.fromtimestamp(int(said), UTC) if said.isdigit() else None


def codex_last_wrote(record: dict[str, Any]) -> datetime | None:
    transcripts = Path(record["files"]).glob("sessions/**/*.jsonl") if record.get("files") else ()
    return max(filter(None, (newest_write(transcripts), moment_tmux_gives(record, "#{window_activity}"))), default=None)


def last_wrote(record: dict[str, Any]) -> datetime | None:
    return {"claude": claude_last_wrote, "codex": codex_last_wrote}[record["harness"]](record)


def what_a_running_builder_does(record: dict[str, Any], now: datetime) -> tuple[str, str]:
    ran = f"running for {span(since(record['started_at'], now))}"
    wrote = last_wrote(record)
    if wrote is None:
        return "unknown", f"{ran}, but its transcript was not found, so whether it works is unknown"
    if now - wrote > QUIET_AFTER:
        return "quiet", f"{ran}, wrote nothing for {span(now - wrote)}"
    return "working", f"{ran}, last wrote {span(now - wrote)} ago"


def what_an_ended_builder_did(record: dict[str, Any], now: datetime) -> str:
    ended = moment_tmux_gives(record, "#{pane_dead_time}") if is_recorded_server(record) else None
    if ended is None:
        return f"started {span(since(record['started_at'], now))} ago, not closed"
    return f"ran {span(ended - datetime.fromisoformat(record['started_at']))}, ended {span(now - ended)} ago, not closed"


def line_of(record: dict[str, Any], state: str, said: str) -> str:
    seat = "" if record.get("seat") else "  (seat not recorded)"
    return f"{state:<8} {record['name']}  {record.get('issue') or 'no issue'}  {record['harness']}  {said}{seat}"


def builder_line(record: dict[str, Any], now: datetime) -> tuple[int, str]:
    try:
        if record.get("on"):
            state = state_there(record)[0].replace("running", "working")
            said = f"started {span(since(record['started_at'], now))} ago, on {record['on']['place']}"
            return NEED.get(state, NEED["unknown"]), line_of(record, state, said)
        state = need_of(record)
        if state == "running":
            state, said = what_a_running_builder_does(record, now)
        elif state == "ended":
            said = what_an_ended_builder_did(record, now)
        elif state == "limited":
            said = f"ended at the login's limit, continue on Use next: launch.py tell {record['name']} FILE"
        elif state == "asks":
            said = f"{what_an_ended_builder_did(record, now)}, waits for an answer: launch.py tell {record['name']} FILE"
        else:
            state, said = "unknown", state.removeprefix("unknown: ")
        if waiting := len(untaken(record)):
            said += f", {counted(waiting, 'message', 'messages')} not taken yet"
    except UNREADABLE as error:
        state, said = "unknown", str(error)
    return NEED[state], line_of(record, state, said)


def builders_part(builders: Builders, now: datetime) -> Part:
    title = "Builders"
    if builders.unknown:
        return Part(title, unknown=builders.unknown)
    with ThreadPoolExecutor(AT_ONCE) as pool:
        lines = sorted(pool.map(partial(builder_line, now=now), builders.open))
    others = [f"{builders.of_other_seats} open builders of other seats are not shown"] if builders.of_other_seats else []
    others += ["this folder names no seat, so every seat's builders are shown"] if builders.of_every_seat else []
    unreadable = [f"UNKNOWN: {problem}" for problem in builders.unreadable]
    return Part(title, (*unreadable, *(line for _, line in lines)), tuple(others), "; ".join(("no builder is open", *others)))


def git(folder: Path, *arguments: str) -> str:
    return said_by(f"git {arguments[0]} in {folder}", ["git", "--no-optional-locks", "-C", str(folder), *arguments], GIT_SECONDS)


def worktrees_of(checkout: Path) -> list[Worktree]:
    found: list[Worktree] = []
    for block in git(checkout, "worktree", "list", "--porcelain").split("\n\n"):
        said = {key: value for key, _, value in (line.partition(" ") for line in block.splitlines())}
        if "worktree" in said and "bare" not in said:
            branch = said.get("branch", "").removeprefix("refs/heads/") or "no branch"
            found.append(Worktree(Path(said["worktree"]), branch, said.get("locked")))
    return found


def counted(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


def unsaved_in(worktree: Worktree) -> list[str]:
    if not worktree.path.is_dir():
        return ["UNKNOWN: its folder is gone"]
    try:
        uncommitted = len(git(worktree.path, "status", "--porcelain", "--untracked-files=all").splitlines())
        unpushed = int(git(worktree.path, "rev-list", "--count", "HEAD", "--not", "--remotes"))
    except UNREADABLE as error:
        return [f"UNKNOWN: {error}"]
    return [
        *([counted(uncommitted, "uncommitted file", "uncommitted files")] if uncommitted else []),
        *([counted(unpushed, "commit no remote has", "commits no remote has")] if unpushed else []),
    ]


def top_of(folder: Path) -> Path | None:
    try:
        return Path(git(folder, "rev-parse", "--show-toplevel").strip())
    except UnavailableError:
        return None


def branch_in(folder: Path) -> str:
    try:
        return git(folder, "branch", "--show-current").strip() or "no branch"
    except UnavailableError:
        return "no branch"


def where_builders_work(builders: Builders) -> dict[Path, list[str]]:
    places: dict[Path, list[str]] = {}
    for record in builders.open:
        folder = Path(record["cwd"])
        places.setdefault(top_of(folder) or folder if folder.is_dir() else folder, []).append(record["name"])
    return places


def unsaved_line(worktree: Worktree, builders: list[str]) -> tuple[int, str] | None:
    unsaved = unsaved_in(worktree)
    if not unsaved:
        return None
    locked = [] if worktree.locked is None else [f"locked: {worktree.locked or 'no reason given'}"]
    works = [f"builder {', '.join(builders)} works here"] if builders else []
    need = 0 if any("no remote has" in part or "UNKNOWN" in part for part in unsaved) else 1
    return need, f"{worktree.path.name}  {worktree.branch}  {'; '.join((*works, *unsaved, *locked))}"


def unsaved_part(here: Path, builders: Builders) -> Part:
    title = "Unsaved work"
    places = where_builders_work(builders)
    worktrees: list[Worktree] = []
    unknown = ""
    try:
        worktrees = worktrees_of(here)
    except UnavailableError as error:
        unknown = f"UNKNOWN: this repository's worktrees could not be listed: {error}"
    listed = {worktree.path for worktree in worktrees}
    for place in places.keys() - listed:
        worktrees.append(Worktree(place, branch_in(place)))
    with ThreadPoolExecutor(AT_ONCE) as pool:
        found = list(pool.map(unsaved_line, worktrees, (places.get(worktree.path, []) for worktree in worktrees)))
    lines = sorted(line for line in found if line is not None)
    clean = len(worktrees) - len(lines)
    nothing = f"{counted(clean, 'worktree holds', 'worktrees hold')} nothing unsaved"
    return Part(title, (*([unknown] if unknown else []), *(line for _, line in lines)), (nothing,) if clean else (), nothing)


def answered_once() -> dict[str, Any]:
    fields = ["-F", "owner={owner}", "-F", "repo={repo}", "-f", f"query={ONE_REQUEST}"]
    said = said_by("gh api graphql", ["gh", "api", "graphql", *fields], GITHUB_SECONDS)
    found = json.loads(said).get("data")
    if not is_json_object(found) or not is_json_object(found.get("repository")):
        message = "GitHub's answer names no repository"
        raise UnavailableError(message)
    return found


def login_of(word: dict[str, Any]) -> str:
    author = word.get("author")
    return author["login"] if is_json_object(author) else "a deleted account"


def checks_of(commit: object) -> str:
    rollup = commit.get("statusCheckRollup") if is_json_object(commit) else None
    return CHECKS.get(rollup.get("state", ""), "waiting") if is_json_object(rollup) else "none"


def state_of_pull_request(pull: dict[str, Any]) -> tuple[str, str]:
    commits = objects_in(pull["commits"]["nodes"])
    checks = checks_of(commits[-1].get("commit") if commits else None)
    if pull["mergeable"] == "CONFLICTING":
        return "conflict", f"in conflict with its base, checks {checks}"
    if checks == "failed":
        return "failed", "checks failed"
    if checks == "none":
        return "waiting", "no checks have run on its head"
    if checks == "waiting" or pull["mergeable"] != "MERGEABLE":
        return "waiting", "checks run" if checks == "waiting" else "checks passed, GitHub has not said whether it merges"
    return ("draft", "a draft, checks passed") if pull["isDraft"] else ("ready", "checks passed, no conflict")


def is_an_outsiders(item: dict[str, Any]) -> bool:
    author = item.get("author")
    is_a_person = not is_json_object(author) or author.get("__typename") == "User"
    return is_a_person and item.get("authorAssociation") not in INSIDERS


def titled(item: dict[str, Any]) -> str:
    title = "(an outsider's title, not shown)" if is_an_outsiders(item) else " ".join(str(item["title"]).split())[:60]
    return f"#{item['number']} {title}"


def not_read(connection: dict[str, Any], kind: str) -> list[str]:
    more = int(connection["totalCount"]) - len(connection["nodes"])
    return [f"{more} more open {kind} were not read"] if more > 0 else []


def main_branch(repository: dict[str, Any]) -> tuple[str, str]:
    branch = repository.get("defaultBranchRef")
    if not is_json_object(branch) or not is_json_object(branch.get("target")):
        return "none", "the repository has no default branch"
    checks = checks_of(branch["target"])
    said = {"passed": "passed", "failed": "FAILED", "waiting": "are not finished", "none": "have not started"}[checks]
    return checks, f"{branch['name']}'s checks {said} at {branch['target'].get('abbreviatedOid')}"


def pull_requests_part(repository: dict[str, Any]) -> Part:
    pulls = repository["pullRequests"]
    states = [(*state_of_pull_request(pull), titled(pull)) for pull in objects_in(pulls["nodes"])]
    lines = [f"{state:<8} {title}  {said}" for state, said, title in sorted(states, key=lambda found: PULL_REQUEST_NEED[found[0]])]
    checks, default = main_branch(repository)
    urgent, calm = ([default], []) if checks == "failed" else ([], [default])
    return Part(
        "Pull requests", (*urgent, *lines), (*not_read(pulls, "pull requests"), *calm), f"no pull request is open; {default}"
    )


def last_word(item: dict[str, Any], replies: str) -> dict[str, Any]:
    return (objects_in(item[replies]["nodes"]) or [item])[-1]


def unanswered_part(found: dict[str, Any], now: datetime) -> Part:
    me = str(found["viewer"]["login"]).removesuffix("[bot]")
    repository = found["repository"]
    threads = [
        (last_word(item, replies), kind, item)
        for kind, replies, connection in (("issue", "comments", "issues"), ("pull request", "timelineItems", "pullRequests"))
        for item in objects_in(repository[connection]["nodes"])
    ]
    waiting = sorted(
        (word["createdAt"], f"{titled(item)}  {kind}, last word {login_of(word)}'s, {span(since(word['createdAt'], now))} ago")
        for word, kind, item in threads
        if login_of(word) != me
    )
    unread = (*not_read(repository["issues"], "issues"), *not_read(repository["pullRequests"], "pull requests"))
    return Part("Unanswered", tuple(line for _, line in waiting), unread, "no comment is unanswered", partly_read=bool(unread))


def cost_of(found: dict[str, Any]) -> str:
    limit = found["rateLimit"]
    return f"GitHub: 1 request, cost {limit['cost']}, {limit['remaining']} of {limit['limit']} left this hour"


def github_parts(now: datetime) -> tuple[list[Part], str]:
    try:
        found = answered_once()
        return [pull_requests_part(found["repository"]), unanswered_part(found, now)], cost_of(found)
    except UNREADABLE as error:
        problem = f"{error.__class__.__name__}: {error}" if isinstance(error, (KeyError, TypeError, IndexError)) else str(error)
        return [Part("Pull requests and comments", unknown=problem)], "GitHub: 1 request, unanswered"


def questions_part() -> Part | None:
    title = "Questions to Chris"
    try:
        said = said_by("questions.py", ["uv", "run", "--script", "--quiet", str(QUESTIONS), "read", "--for-look"], QUESTIONS_SECONDS)
        found = json.loads(said)
        if found.get("no_login"):
            return None
        if found.get("unknown"):
            return Part(title, unknown=str(found["unknown"]))
        waiting = list(map(int, found["for_chris"]))
        count = f"{counted(len(waiting), 'question waits', 'questions wait')} for Chris{f', Q{waiting[0]} first' if waiting else ''}"
        return Part(title, tuple(map(str, found["lines"])), (count,) if waiting else (), count if waiting else "no question is open")
    except UNREADABLE as error:
        return Part(title, unknown=f"{error.__class__.__name__}: {error}")


def questions_parts() -> list[Part]:
    part = questions_part()
    return [part] if part else []


def stranger_parts() -> list[Part]:
    title = "Why still open, asked by the stranger"
    try:
        said = said_by("stranger.py", ["uv", "run", "--script", "--quiet", str(STRANGER), "read", "--for-look"], QUESTIONS_SECONDS)
        found = json.loads(said)
        days, problems = list(map(str, found["since"])), list(map(str, found["problems"]))
        lines: list[str] = []
        if days:
            waits = counted(len(days), "item waits", "items wait")
            lines.append(f"{waits} for your answer, the first since {min(days)}: stranger.py read")
        if nobody_asked := int(found["nobody_asked"]):
            says = counted(nobody_asked, "of them says it waits", "of them say they wait")
            lines.append(f"{says} for Chris, and nobody asked him")
        if found["late"]:
            lines.append(f"LATE: {found['late']}")
        if problems:
            count = counted(len(problems), "problem", "problems")
            lines.append(f"UNKNOWN: {count} in the round of {found['day']}: {problems[0]}")
        return [Part(title, tuple(lines))] if lines else []
    except UNREADABLE as error:
        return [Part(title, unknown=f"{error.__class__.__name__}: {error}")]


def together[T](asked: dict[str, Callable[[], T]], late: Callable[[str], T]) -> dict[str, T]:
    answers: dict[str, T] = {}

    def ask(name: str) -> None:
        answers[name] = asked[name]()

    threads = [threading.Thread(target=ask, args=(name,), daemon=True) for name in asked]
    for thread in threads:
        thread.start()
    deadline = datetime.now(UTC) + timedelta(seconds=ANSWER_WITHIN_SECONDS)
    for thread in threads:
        thread.join(max((deadline - datetime.now(UTC)).total_seconds(), 0))
    return {name: answers.get(name, late(name)) for name in asked}


def clipped(line: str) -> str:
    return line if len(line) <= WIDTH else f"{line[: WIDTH - 1]}…"


def shown(part: Part) -> list[str]:
    if part.unknown:
        return [f"{part.title}: UNKNOWN: {part.unknown}"]
    if not part.lines:
        return [f"{part.title}: {part.nothing} in what was read ({'; '.join(part.notes)})"]
    left_out = len(part.lines) - MOST_SHOWN
    more = [f"  and {left_out} more lines left out"] if left_out > 0 else []
    notes = [f"  ({'; '.join(part.notes)})"] if part.notes else []
    return [f"{part.title}:", *(f"  {line}" for line in part.lines[:MOST_SHOWN]), *more, *notes]


def has_something_to_say(part: Part) -> bool:
    return bool(part.unknown or part.lines or part.partly_read)


def printed(parts: list[Part], header: str, cost: str) -> str:
    listed = [line for part in parts if has_something_to_say(part) for line in shown(part)]
    nothing = "; ".join(part.nothing for part in parts if not has_something_to_say(part))
    if not listed:
        return clipped(f"{header}: nothing to list: {nothing}. {cost}.")
    rest = [f"Nothing else: {nothing}."] if nothing else []
    return "\n".join(map(clipped, (f"{header} ({cost})", *listed, *rest)))


def looked(here: Path, now: datetime) -> str:
    found: Future[tuple[str | None, Builders]] = Future()

    def find_the_seat_and_its_builders() -> None:
        named = seat_of(here)
        found.set_result((named, open_builders(named)))

    threading.Thread(target=find_the_seat_and_its_builders, daemon=True).start()
    late = f"did not answer within {ANSWER_WITHIN_SECONDS} seconds"
    asked: dict[str, Callable[[], tuple[list[Part], str]]] = {
        "Questions to Chris": lambda: (questions_parts(), ""),
        "Why still open": lambda: (stranger_parts(), ""),
        "Builders": lambda: ([builders_part(found.result()[1], now)], ""),
        "Unsaved work": lambda: ([unsaved_part(here, found.result()[1])], ""),
        "Pull requests and comments": lambda: github_parts(now),
    }
    answers = together(asked, lambda name: ([Part(name, unknown=late)], "GitHub: 1 request, unanswered"))
    parts = [part for listed, _ in answers.values() for part in listed]
    seat = found.result()[0] if found.done() else None
    where = Path(seat).parent.name if seat else here.name
    return printed(parts, f"look at {where}, {now.astimezone():%H:%M}", answers["Pull requests and comments"][1])


def main() -> int:
    say(looked(Path.cwd(), datetime.now(UTC)))
    sys.stdout.flush()
    return 0


def leave_without_waiting_for_a_stalled_read(exit_code: int) -> None:
    os._exit(exit_code)


if __name__ == "__main__":
    leave_without_waiting_for_a_stalled_read(main())
