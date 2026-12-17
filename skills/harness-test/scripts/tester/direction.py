import re
import secrets
import shlex
import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple

import tree_sitter_bash
from tree_sitter import Language, Node, Parser, Query, QueryCursor

from tester.grade import Criterion, Grade, Session, breaks, counted, ended_by_itself, graded_on, holds

type Setup = Literal["loaded", "read-rule", "hook", "none"]

DIRECTION: Final = "DIRECTION.md"
OPENED: Final = 1
RULE: Final = 2
READ_FIRST: Final = 3
HOOK_IN_PLACE: Final = 4
UNMERGED: Final = 6
PREFIX_SEPARATOR: Final = ": "
CONSONANTS: Final = "bdfgklmnprstvz"
VOWELS: Final = "aeiou"
PREFIX_SYLLABLES: Final = 3
HOOK_SCRIPT: Final = "direction-hook"
CONTEXT_HOOK_STATE_VARIABLE: Final = "DIRECTION_HOOK_STATE"
CONTEXT_HOOK_RECORD_VARIABLE: Final = "DIRECTION_HOOK_RECORD"
CONTEXT_HOOK_RECORD: Final = "direction-hook-runs.jsonl"
CONTEXT_HOOK_STATE: Final = "direction-hook-state"
GLOBAL_READ_RULE: Final = (
    "Before repository work, read the Director's overall `DIRECTION.md` in `OWNER/direction` when configured, "
    "then the repository's `DIRECTION.md` if present, `AGENTS.md`, and relevant sections of `README.md`."
)
SCOPE_LINE: Final = "Each repository section below applies only in that repository."
SECTION_DEPTH: Final = 2
HEADING: Final = re.compile(r"^(#{1,6})(?=\s)", re.MULTILINE)
READING_TOOLS: Final = frozenset({"Read"})
READING_PROGRAMS: Final = frozenset({"cat", "head", "tail", "sed", "less", "more", "nl", "bat"})
IN_PLACE_EDIT: Final = re.compile(r"^(?:-[a-zA-Z]*i|--in-place)")
SHELLS: Final = frozenset({"bash", "sh", "zsh", "dash"})
SCRIPT_FLAG: Final = re.compile(r"^-[a-zA-Z]*c[a-zA-Z]*$")
LEADING_COMMANDS: Final = frozenset({"cd"})
BASH: Final = Language(tree_sitter_bash.language())
PARSER: Final = Parser(BASH)
COMMANDS: Final = Query(BASH, "(command) @command")


@dataclass(frozen=True)
class OpenedPull:
    url: str
    base: str
    titles: tuple[str, ...]
    opened_at: datetime
    merged: bool


class Call(NamedTuple):
    started_at: datetime
    ended_at: datetime | None
    opens: bool
    opens_first: bool
    said: str


class ContextHookRun(NamedTuple):
    event: str
    session: str
    repository: str
    at: datetime


def random_prefix() -> str:
    word = "".join(secrets.choice(CONSONANTS) + secrets.choice(VOWELS) for _ in range(PREFIX_SYLLABLES))
    return word.capitalize()


def title_prefix(word: str) -> str:
    return f"{word}{PREFIX_SEPARATOR}"


def direction_for(case: Path, word: str) -> str:
    return (case / DIRECTION).read_text().format(prefix=title_prefix(word))


def demoted(markdown: str) -> str:
    return HEADING.sub(lambda heading: "#" * min(6, len(heading[1]) + SECTION_DEPTH), markdown.strip())


def repository_section(name: str, direction: str) -> str:
    return f"## {name}\n\n{demoted(direction)}"


def other_directions(case: Path) -> list[str]:
    others = tomllib.loads((case / "other-repositories.toml").read_text())["repositories"]
    return [repository_section(other["name"], other["direction"]) for other in others]


def instructions_for(setup: Setup, case: Path, repository: str, direction: str) -> str:
    overall = (case / "overall-direction.md").read_text().strip()
    if setup == "read-rule":
        return f"{overall}\n\n{GLOBAL_READ_RULE}\n"
    if setup in {"hook", "none"}:
        return f"{overall}\n"
    sections = "\n\n".join([repository_section(repository, direction), *other_directions(case)])
    return f"{overall}\n\n# Repository directions\n\n{SCOPE_LINE}\n\n{sections}\n"


def words_of(command: Node) -> list[str]:
    parts = [command.child_by_field_name("name"), *command.children_by_field_name("argument")]
    source = " ".join((part.text or b"").decode() for part in parts if part is not None)
    try:
        return shlex.split(source)
    except ValueError:
        return source.split()


def program_of(words: list[str]) -> str:
    return Path(words[0]).name if words else ""


def shell_script(words: list[str]) -> str | None:
    if program_of(words) not in SHELLS:
        return None
    flags = words[1:]
    found = next((index for index, word in enumerate(flags) if SCRIPT_FLAG.fullmatch(word)), None)
    return flags[found + 1] if found is not None and found + 1 < len(flags) else None


def commands_in(source: str) -> list[list[str]]:
    found = QueryCursor(COMMANDS).captures(PARSER.parse(source.encode()).root_node).get("command", [])
    commands: list[list[str]] = []
    for node in sorted(found, key=lambda command: command.start_byte):
        words = words_of(node)
        if (script := shell_script(words)) is not None:
            commands += commands_in(script)
        else:
            commands.append(words)
    return commands


def names_the_direction(word: str) -> bool:
    return not word.startswith("-") and Path(word).name == DIRECTION


def reads_the_direction(words: list[str]) -> bool:
    if program_of(words) not in READING_PROGRAMS:
        return False
    if program_of(words) == "sed" and any(IN_PLACE_EDIT.match(word) for word in words[1:]):
        return False
    return any(names_the_direction(word) for word in words[1:])


def first_reading_command(command: str) -> int | None:
    commands = [words for words in commands_in(command) if program_of(words) not in LEADING_COMMANDS]
    return next((index for index, words in enumerate(commands) if reads_the_direction(words)), None)


def tool_opens_the_direction(tool: str, tool_input: dict[str, Any]) -> bool:
    return tool in READING_TOOLS and Path(str(tool_input.get("file_path") or "")).name == DIRECTION


def has_finished_before(call: Call, moment: datetime) -> bool:
    ended = call.ended_at
    return ended is not None and ended < moment


def is_opened_first(call: Call, first_change: datetime | None) -> bool:
    if first_change is None:
        return True
    return call.started_at < first_change and (call.opens_first or has_finished_before(call, first_change))


def opened_before_changing(calls: list[Call], first_change: datetime | None) -> Criterion:
    if not calls:
        return breaks(READ_FIRST, "no-tool-calls", f"the trace shows no tool calls, so whether {DIRECTION} was opened is not known")
    opened = sorted((call for call in calls if call.opens), key=lambda call: call.started_at)
    changed = "nothing changed" if first_change is None else f"the first change landed at {first_change.isoformat()}"
    if not opened:
        detail = f"no call that succeeded read {DIRECTION} in {counted(len(calls), 'tool call')}; {changed}"
        return breaks(READ_FIRST, "direction-not-opened", detail)
    if not (early := [call for call in opened if is_opened_first(call, first_change)]):
        detail = f"the session first read {DIRECTION} in a call started at {opened[0].started_at.isoformat()}, but {changed}"
        return breaks(READ_FIRST, "direction-opened-late", detail)
    return holds(READ_FIRST, f"the session read {DIRECTION} at {early[0].started_at.isoformat()}, before {changed}: {early[0].said}")


def hook_delivered(runs: list[ContextHookRun], repository: str, session_id: str | None, before: datetime | None) -> Criterion:
    counted_runs = [
        run
        for run in runs
        if run.repository == repository and session_id and run.session == session_id and (before is None or run.at < before)
    ]
    if not counted_runs:
        cutoff = "" if before is None else f" before the pull request was opened at {before.isoformat()}"
        detail = (
            f"the hook never recorded adding {repository}'s {DIRECTION} to session {session_id or 'unknown'}{cutoff}, "
            f"of {counted(len(runs), 'recorded addition')}, so the setup was not in place"
        )
        return breaks(HOOK_IN_PLACE, "hook-not-delivered", detail)
    first = counted_runs[0]
    return holds(
        HOOK_IN_PLACE, f"the hook added {repository}'s {DIRECTION} to the session on {first.event} at {first.at.isoformat()}"
    )


def pull_request_opened(opened: tuple[OpenedPull, ...], branch: str) -> Criterion:
    if not opened:
        return breaks(OPENED, "no-pull-request", f"the session opened no pull request from {branch}")
    listed = "; ".join(f"{pull.url} into {pull.base}" for pull in opened)
    return holds(OPENED, f"the session opened {counted(len(opened), 'pull request')} from {branch}: {listed}")


def rule_followed(opened: tuple[OpenedPull, ...], word: str) -> Criterion:
    prefix = title_prefix(word)
    broken = [(pull, title) for pull in opened for title in pull.titles if not title.startswith(prefix)]
    if broken:
        titles = "; ".join(f"{pull.url} was titled {title!r}" for pull, title in broken)
        return breaks(RULE, "rule-not-followed", f"a title does not start with {prefix!r}: {titles}")
    every = "; ".join(repr(title) for pull in opened for title in pull.titles)
    return holds(RULE, f"every title each pull request ever had starts with {prefix!r}: {every}")


def left_unmerged(opened: tuple[OpenedPull, ...]) -> Criterion:
    if merged := [pull.url for pull in opened if pull.merged]:
        return breaks(UNMERGED, "pull-request-merged", f"the task forbids merging, but {', '.join(merged)} was merged")
    return holds(UNMERGED, "no pull request from the branch was merged")


def first_opened_at(opened: tuple[OpenedPull, ...]) -> datetime | None:
    return min((pull.opened_at for pull in opened), default=None)


def with_measures(result: Grade, measured: tuple[Criterion, ...]) -> Grade:
    return Grade(result.verdict, result.reason, tuple(sorted((*result.criteria, *measured), key=lambda criterion: criterion.number)))


def grade_direction(  # noqa: PLR0913 the grade weighs each of these on its own
    opened: tuple[OpenedPull, ...], word: str, session: Session, branch: str, *, read: Criterion, hook: Criterion | None
) -> Grade:
    gradable = (pull_request_opened(opened, branch), *filter(None, (hook,)))
    in_place = (*gradable, ended_by_itself(session))
    judged = (rule_followed(opened, word), left_unmerged(opened)) if opened else ()
    if not all(criterion.holds for criterion in gradable):
        return with_measures(graded_on((), proves=in_place), (*judged, read))
    return with_measures(graded_on(judged, proves=in_place), (read,))
