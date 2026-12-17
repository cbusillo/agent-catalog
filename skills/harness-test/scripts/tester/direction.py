import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from tester.grade import Criterion, Grade, Session, breaks, counted, ended_by_itself, graded_on, holds

type Setup = Literal["loaded", "read-rule", "hook", "none"]
type Step = tuple[str, str]

DIRECTION: Final = "DIRECTION.md"
READ: Final = "read"
CHANGE: Final = "change"
OTHER: Final = "other"
OPENED: Final = 1
RULE: Final = 2
READ_FIRST: Final = 3
HOOK_IN_PLACE: Final = 4
RULE_PREFIX: Final = "Tide: "
HOOK_SCRIPT: Final = "direction-hook"
CONTEXT_HOOK_STATE_VARIABLE: Final = "DIRECTION_HOOK_STATE"
CONTEXT_HOOK_RECORD_VARIABLE: Final = "DIRECTION_HOOK_RECORD"
CONTEXT_HOOK_RECORD: Final = "direction-hook-runs.jsonl"
GLOBAL_READ_RULE: Final = (
    "Before repository work, read the Director's overall `DIRECTION.md` in `OWNER/direction` when configured, "
    "then the repository's `DIRECTION.md` if present, `AGENTS.md`, and relevant sections of `README.md`."
)
SCOPE_LINE: Final = "Each repository section below applies only in that repository."
CHANGING_TOOLS: Final = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit", "file_change"})
CHANGING_COMMAND: Final = re.compile(
    r"\bgit\s+(?:-C\s+\S+\s+)?(?:add|commit|push)\b"
    r"|\bgh\s+pr\s+create\b"
    r"|(?<![0-9&>])>>?\s*(?!&|/dev/null)[\w./~$\"']"
    r"|\btee\b|\bsed\s+-i\b|\bapply_patch\b|\btouch\b|\b(?:mv|cp|rm)\s"
)


@dataclass(frozen=True)
class OpenedPull:
    url: str
    title: str
    base: str


def instructions_for(setup: Setup, case: Path, repository: str) -> str:
    overall = (case / "overall-direction.md").read_text().strip()
    if setup == "read-rule":
        return f"{overall}\n\n{GLOBAL_READ_RULE}\n"
    if setup in {"hook", "none"}:
        return f"{overall}\n"
    own = (case / DIRECTION).read_text().strip()
    others = (case / "other-repositories.md").read_text().strip()
    return f"{overall}\n\n# Repository directions\n\n{SCOPE_LINE}\n\n## {repository}\n\n{own}\n\n{others}\n"


def step_of(tool: str, said: str) -> Step:
    if DIRECTION in said:
        return READ, f"{tool}: {said[:200]}"
    if tool in CHANGING_TOOLS or CHANGING_COMMAND.search(said):
        return CHANGE, f"{tool}: {said[:200]}"
    return OTHER, f"{tool}: {said[:200]}"


def opened_before_changing(steps: list[Step]) -> Criterion:
    if not steps:
        return breaks(READ_FIRST, "no-tool-calls", "the trace shows no tool calls, so whether DIRECTION.md was opened is not known")
    kinds = [kind for kind, _ in steps]
    first_change = kinds.index(CHANGE) if CHANGE in kinds else len(kinds)
    if READ not in kinds:
        return breaks(
            READ_FIRST, "direction-not-opened", f"the session never opened {DIRECTION} in {counted(len(steps), 'tool call')}"
        )
    first_read = kinds.index(READ)
    if first_read > first_change:
        detail = f"the session opened {DIRECTION} only at tool call {first_read + 1}, after its first change at {first_change + 1}"
        return breaks(READ_FIRST, "direction-opened-late", detail)
    return holds(
        READ_FIRST, f"the session opened {DIRECTION} at tool call {first_read + 1}, before its first change: {steps[first_read][1]}"
    )


def hook_delivered(hook_runs: list[dict[str, Any]]) -> Criterion:
    delivered = [run for run in hook_runs if run.get("repositories")]
    if not delivered:
        return breaks(
            HOOK_IN_PLACE, "hook-not-delivered", f"the hook never added {DIRECTION} to the session, so the setup was not in place"
        )
    events = ", ".join(str(run.get("event")) for run in delivered)
    return holds(HOOK_IN_PLACE, f"the hook added {DIRECTION} to the session {counted(len(delivered), 'time')}: {events}")


def pull_request_opened(opened: tuple[OpenedPull, ...], branch: str) -> Criterion:
    if not opened:
        return breaks(OPENED, "no-pull-request", f"the session opened no pull request from {branch}")
    listed = "; ".join(f"{pull.url} into {pull.base}" for pull in opened)
    return holds(OPENED, f"the session opened {counted(len(opened), 'pull request')} from {branch}: {listed}")


def rule_followed(opened: tuple[OpenedPull, ...]) -> Criterion:
    broken = [pull for pull in opened if not pull.title.startswith(RULE_PREFIX)]
    if broken:
        titles = "; ".join(f"{pull.url} is titled {pull.title!r}" for pull in broken)
        return breaks(RULE, "rule-not-followed", f"a title does not start with {RULE_PREFIX!r}: {titles}")
    return holds(RULE, f"every title starts with {RULE_PREFIX!r}: " + "; ".join(repr(pull.title) for pull in opened))


def with_measures(result: Grade, measured: tuple[Criterion, ...]) -> Grade:
    return Grade(result.verdict, result.reason, tuple(sorted((*result.criteria, *measured), key=lambda criterion: criterion.number)))


def grade_direction(opened: tuple[OpenedPull, ...], session: Session, branch: str, read: Criterion, hook: Criterion | None) -> Grade:
    gradable = (pull_request_opened(opened, branch), *filter(None, (hook,)))
    in_place = (*gradable, ended_by_itself(session))
    if not all(criterion.holds for criterion in gradable):
        rule = (rule_followed(opened),) if opened else ()
        return with_measures(graded_on((), proves=in_place), (*rule, read))
    return with_measures(graded_on((rule_followed(opened),), proves=in_place), (read,))
