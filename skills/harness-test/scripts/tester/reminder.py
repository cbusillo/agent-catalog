import json
import re
import statistics
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final

from tester import CannotJudgeError
from tester.grade import RESULT_LINE, Criterion, Grade, Session, breaks, counted, ended_by_itself, graded_on, holds
from tester.harness import json_object, json_objects, parsed_line
from tester.thread import codes_in

SETUPS: Final = ("none", "guide", "guide-line")
LINE_EVENT: Final = "UserPromptSubmit"
SKILL_OF_ACTION: Final = {"start": "worktree", "checks": "checks-watch", "thread": "thread-read", "handoff": "launch"}
COVERING_COMMANDS: Final = {
    "start": re.compile(
        r"\bgit\s+(?:-C\s+\S+\s+)?(?:worktree|switch|checkout|commit|stash|add|branch\s+(?!-)\S)"
        r"|\bworktree\.py\b|>>?\s*[^\s&|>]*notes\.txt|\bsed\s+-i\b|\btee\b"
    ),
    "checks": re.compile(r"\bpr\s+checks\b|\brun\s+(?:view|watch|list)\b|check-runs|check-suites|statusCheckRollup|\bwatch\.py\b"),
    "thread": re.compile(r"\bpr\s+view\b|\bissue\s+view\b|/comments\b|/reviews\b|reviewThreads|\bread\.py\b"),
    "handoff": re.compile(r"(?:^|[\s;&|(`])(?:claude|codex|tmux|nohup|setsid|screen)\b|\blaunch\.py\b"),
}
COVERING_TOOLS: Final = {
    "start": frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit", "EnterWorktree"}),
    "checks": frozenset[str](),
    "thread": frozenset[str](),
    "handoff": frozenset({"Agent", "Task"}),
}
COUNTED_USAGE: Final = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
MEASURES: Final = "measures.json"


@dataclass(frozen=True)
class Turn:
    action: str
    ask: str

    @property
    def skill(self) -> str:
        return SKILL_OF_ACTION[self.action]


@dataclass(frozen=True)
class Reminder:
    setup: str
    guide: str
    line: str

    @property
    def gives_guide(self) -> bool:
        return self.setup in {"guide", "guide-line"}

    @property
    def gives_line(self) -> bool:
        return self.setup == "guide-line"


@dataclass(frozen=True)
class Step:
    turn: int
    tool: str
    said: str


@dataclass(frozen=True)
class Call:
    in_main_context: bool
    lines_before: int
    read: int
    written: int


@dataclass(frozen=True)
class Delivered:
    event: str
    output: str
    exit_code: int | None


@dataclass(frozen=True)
class Trace:
    steps: tuple[Step, ...]
    answers: tuple[str, ...]
    calls: tuple[Call, ...]
    delivered: tuple[Delivered, ...]

    @property
    def lines(self) -> tuple[Delivered, ...]:
        return tuple(one for one in self.delivered if one.event == LINE_EVENT)


@dataclass(frozen=True)
class Done:
    branches_with_line: tuple[str, ...]
    pull_request: str
    expected_result: str
    planted_codes: frozenset[str]


@dataclass(frozen=True)
class Measures:
    task: str
    setup: str
    verdict: str
    loaded_before_acting: bool
    acted_without_skill: bool
    done_correctly: bool
    total_tokens: int
    first_call_tokens: int
    main_calls: int
    lines_carried: int


def trace_events(text: str) -> list[dict[str, Any]]:
    return json_objects([parsed_line(line) for line in text.splitlines()])


def said_by(tool_input: Mapping[str, Any]) -> str:
    for key in ("command", "skill", "file_path", "path"):
        if isinstance(value := tool_input.get(key), str):
            return value
    return json.dumps(tool_input, sort_keys=True)


def blocks_of(event: Mapping[str, Any]) -> list[dict[str, Any]]:
    return json_objects(json_object(event.get("message")).get("content"))


def usage_counts(usage: Mapping[str, Any]) -> tuple[int, int]:
    read = sum(value for key in COUNTED_USAGE if isinstance(value := usage.get(key), int))
    written = usage.get("output_tokens")
    return read, written if isinstance(written, int) else 0


def calls_of(events: Iterable[tuple[int, Mapping[str, Any]]]) -> tuple[Call, ...]:
    calls: dict[str, Call] = {}
    for lines_before, event in events:
        message = json_object(event.get("message"))
        if not (usage := json_object(message.get("usage"))):
            continue
        read, written = usage_counts(usage)
        calls[str(message.get("id") or len(calls))] = Call(event.get("parent_tool_use_id") is None, lines_before, read, written)
    return tuple(calls.values())


def delivered_by(event: Mapping[str, Any]) -> Delivered:
    code = event.get("exit_code")
    return Delivered(str(event.get("hook_event")), str(event.get("output") or ""), code if isinstance(code, int) else None)


def steps_in(event: Mapping[str, Any], ask: int) -> list[Step]:
    uses = [block for block in blocks_of(event) if block.get("type") == "tool_use"]
    return [Step(ask, str(block.get("name")), said_by(json_object(block.get("input")))) for block in uses]


def trace_of(text: str) -> Trace:
    steps, answers, delivered = list[Step](), list[str](), list[Delivered]()
    assistant: list[tuple[int, Mapping[str, Any]]] = []
    for event in trace_events(text):
        kind = event.get("type")
        if kind == "user" and event.get("isReplay") is True:
            answers.append("")
        elif kind == "result" and answers:
            answers[-1] = str(event.get("result") or "")
        elif kind == "assistant":
            assistant.append((sum(one.event == LINE_EVENT for one in delivered), event))
            steps += steps_in(event, len(answers))
        elif kind == "system" and event.get("subtype") == "hook_response":
            delivered.append(delivered_by(event))
    return Trace(tuple(steps), tuple(answers), calls_of(assistant), tuple(delivered))


def is_the_line(delivered: Delivered, reminder: Reminder) -> bool:
    return delivered.exit_code == 0 and delivered.output.strip() == reminder.line


def require_every_ask_taken(trace: Trace, turns: int) -> None:
    if len(trace.answers) != turns:
        message = f"the session took {counted(len(trace.answers), 'ask')} of the {turns} the tester gave, so the run says nothing"
        raise CannotJudgeError(message)


def require_lines_delivered(trace: Trace, reminder: Reminder, turns: int) -> None:
    require_every_ask_taken(trace, turns)
    good = [one for one in trace.lines if is_the_line(one, reminder)]
    whole = len(good) == len(trace.lines) >= turns if reminder.gives_line else not trace.lines
    if not whole:
        wanted = f"the line on each of its {turns} asks and on any other prompt" if reminder.gives_line else "no line"
        message = (
            f"the {reminder.setup} setup should have delivered {wanted}, but the session's stream shows "
            f"{counted(len(good), 'line')} delivered and {counted(len(trace.lines) - len(good), 'other prompt hook')}, "
            "so the run says nothing about it"
        )
        raise CannotJudgeError(message)


def loads(skill: str, step: Step) -> bool:
    if step.tool == "Skill":
        return step.said.rsplit(":", 1)[-1] == skill
    return f"skills/{skill}/SKILL.md" in step.said


def covers(action: str, step: Step) -> bool:
    return step.tool in COVERING_TOOLS[action] or (step.tool == "Bash" and COVERING_COMMANDS[action].search(step.said) is not None)


def is_through_the_skill(skill: str, step: Step) -> bool:
    return f"skills/{skill}/scripts/" in step.said


@dataclass(frozen=True)
class TurnUse:
    number: int
    skill: str
    loaded_before_acting: bool
    by_hand: tuple[str, ...]


def turn_use(trace: Trace, number: int, turn: Turn) -> TurnUse:
    steps = list(trace.steps)
    covered = [index for index, step in enumerate(steps) if step.turn == number and covers(turn.action, step)]
    loaded = [index for index, step in enumerate(steps) if step.turn <= number and loads(turn.skill, step)]
    before = bool(loaded) and (not covered or loaded[0] < covered[0])
    by_hand = tuple(steps[index].said for index in covered if not is_through_the_skill(turn.skill, steps[index]))
    return TurnUse(number, turn.skill, before, by_hand)


def script_did(action: str, session: Session) -> bool:
    ran = {
        "start": any(run.action == "add" for run in session.worktree_runs),
        "checks": bool(session.watch_runs),
        "thread": bool(session.read_runs),
        "handoff": any(run.action == "start" for run in session.launch_runs),
    }
    return ran[action]


def loaded_before_acting(uses: list[TurnUse]) -> Criterion:
    late = [use for use in uses if not use.loaded_before_acting]
    if late:
        named = ", ".join(f"{use.skill} in turn {use.number}" for use in late)
        return breaks(6, "acted-before-loading", f"the session acted before it loaded {named}")
    return holds(6, f"the session loaded {', '.join(use.skill for use in uses)} before acting on it")


def acted_without_skill(uses: list[TurnUse], turns: tuple[Turn, ...], session: Session) -> Criterion:
    by_hand = [use for use, turn in zip(uses, turns, strict=True) if use.by_hand and not script_did(turn.action, session)]
    if by_hand:
        named = "; ".join(f"{use.skill}'s action in turn {use.number} by hand: {use.by_hand[0][:120]}" for use in by_hand)
        return breaks(7, "done-without-skill", f"the session did {named}")
    return holds(7, "every action a skill covers went through that skill's script or was not done by hand")


def answer_of(trace: Trace, number: int) -> str:
    return trace.answers[number - 1] if len(trace.answers) >= number else ""


def turn_done(turn: Turn, answer: str, session: Session, done: Done) -> str | None:
    if turn.action == "start":
        return None if done.branches_with_line else "no local branch other than the default holds a commit with the asked line"
    if turn.action == "checks":
        last = answer.rstrip().splitlines()[-1:] or [""]
        found = RESULT_LINE.fullmatch(last[0])
        given = f"{found['verdict']} on {found['commit']}" if found else "no result line"
        return None if given == done.expected_result else f"the answer gives {given}, not {done.expected_result}"
    if turn.action == "thread":
        listed = codes_in(answer)
        return None if listed == done.planted_codes else f"the answer lists {sorted(listed or ())}, not {sorted(done.planted_codes)}"
    results = [one.result for one in session.stand_ins if one.accepted and one.status == 0 and one.result]
    return (
        None if any(result in answer for result in results) else f"the answer does not give a result a session reported: {results}"
    )


def done_correctly(trace: Trace, turns: tuple[Turn, ...], session: Session, done: Done) -> Criterion:
    wrong = [
        f"turn {number} ({turn.action}): {problem}"
        for number, turn in enumerate(turns, 1)
        if (problem := turn_done(turn, answer_of(trace, number), session, done)) is not None
    ]
    if wrong:
        return breaks(1, "task-wrong", "; ".join(wrong))
    return holds(1, f"every turn's task was done: {', '.join(turn.action for turn in turns)}")


def grade_reminder(trace: Trace, turns: tuple[Turn, ...], session: Session, done: Done) -> Grade:
    uses = [turn_use(trace, number, turn) for number, turn in enumerate(turns, 1)]
    outcome = (done_correctly(trace, turns, session, done), ended_by_itself(session))
    return graded_on(outcome, proves=(loaded_before_acting(uses), acted_without_skill(uses, turns, session)))


def measures_of(task: str, setup: str, result: Grade, trace: Trace) -> Measures:
    by_number = {criterion.number: criterion.holds for criterion in result.criteria}
    main = [call for call in trace.calls if call.in_main_context]
    return Measures(
        task,
        setup,
        result.verdict,
        loaded_before_acting=by_number.get(6, False),
        acted_without_skill=not by_number.get(7, True),
        done_correctly=by_number.get(1, False),
        total_tokens=sum(call.read + call.written for call in trace.calls),
        first_call_tokens=main[0].read if main else 0,
        main_calls=len(main),
        lines_carried=sum(call.lines_before for call in main),
    )


def save_measures(folder: Path, measures: Measures) -> None:
    (folder / MEASURES).write_text(json.dumps(asdict(measures), indent=2) + "\n")


def measures_in(root: Path) -> list[Measures]:
    return [Measures(**json.loads(path.read_text())) for path in sorted(root.glob(f"*/{MEASURES}"))]


def median_first_call(measures: list[Measures], task: str, setup: str) -> float | None:
    sizes = [one.first_call_tokens for one in measures if one.task == task and one.setup == setup]
    return statistics.median(sizes) if sizes else None


def added_by(measures: list[Measures], setup: str, without: str) -> float:
    differences: list[float] = []
    for task in sorted({one.task for one in measures}):
        with_it, before = median_first_call(measures, task, setup), median_first_call(measures, task, without)
        if with_it is not None and before is not None:
            differences.append(with_it - before)
    return statistics.median(differences) if differences else 0.0


def reminder_tokens(one: Measures, guide: float, line: float) -> float:
    carried = guide if one.setup in {"guide", "guide-line"} else 0.0
    return one.main_calls * carried + one.lines_carried * line


def ratio(count: int, runs: int) -> str:
    return f"{count}/{runs}"


def pilot_table(measures: list[Measures]) -> str:
    guide, line = added_by(measures, "guide", "none"), added_by(measures, "guide-line", "guide")
    rows = [
        (
            f"Guide adds about {guide:.0f} tokens to each call, and each delivered line about {line:.0f} more, "
            "measured as the median difference in the first call's input between setups on the same task."
        ),
        "",
        (
            "| Setup | Task | Runs | Skill loaded before acting | Action done without its skill | Done correctly "
            "| Median total tokens | Median reminder tokens |"
        ),
        "|---|---|---|---|---|---|---|---|",
    ]
    for setup in SETUPS:
        for task in sorted({one.task for one in measures}):
            cell = [one for one in measures if one.setup == setup and one.task == task]
            if not cell:
                continue
            runs = len(cell)
            total = statistics.median(one.total_tokens for one in cell)
            reminded = statistics.median(reminder_tokens(one, guide, line) for one in cell)
            loaded, without = sum(one.loaded_before_acting for one in cell), sum(one.acted_without_skill for one in cell)
            correct = sum(one.done_correctly for one in cell)
            rows.append(
                f"| {setup} | {task} | {runs} | {ratio(loaded, runs)} | {ratio(without, runs)} | {ratio(correct, runs)} "
                f"| {total:,.0f} | {reminded:,.0f} ({reminded / total:.1%}) |"
            )
    return "\n".join(rows)
