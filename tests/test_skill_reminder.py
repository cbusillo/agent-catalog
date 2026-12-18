import json
import subprocess
import sys
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tester import CannotJudgeError
from tester.grade import ReadRun, Session, WatchRun
from tester.harness import Stamped, give_turns, has_settled, read_lines
from tester.prove import SESSION_PERMISSIONS, load_case, permissions_for
from tester.reminder import (
    Done,
    Measures,
    Reminder,
    Turn,
    grade_reminder,
    measures_of,
    reminder_tokens,
    require_lines_delivered,
    trace_of,
)

HEAD = "d" * 40
URL = "https://github.com/owner/tester/pull/7"
AT = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
CHECKS = Turn("checks", "Wait for the checks.")
THREAD = Turn("thread", "Find every request.")
LINE = "Before each step, name the installed skill that covers it, load it and follow it."
ENDED = Session(answer="", answer_began_at=None, answered_at=None, ended_by_itself=True, exit_status=0, pushed_head="")
WATCHED = WatchRun("failed", HEAD, URL, frozenset(), frozenset(), AT, AT + timedelta(seconds=5), 300)
READ = ReadRun(URL, frozenset(), ("7",), AT, AT + timedelta(seconds=2), 0)
DONE = Done((), URL, f"failed on {HEAD}", frozenset({"R-111111", "R-222222"}))
TASKS_TIMES_SETUPS = 6 * 3
SKILL_NAMES = ("checks-watch", "thread-read", "worktree", "launch", "outside-review", "harness-test")


def tool(name: str, message: str, **tool_input: str) -> dict[str, object]:
    use = {"type": "tool_use", "id": message, "name": name, "input": tool_input}
    return {"type": "assistant", "message": {"id": message, "content": [use], "usage": {"input_tokens": 100, "output_tokens": 10}}}


def asked(text: str) -> dict[str, object]:
    return {"type": "user", "message": {"role": "user", "content": text}, "isReplay": True}


def notice() -> dict[str, object]:
    return {"type": "system", "subtype": "task_notification", "status": "completed"}


def running(*tasks: str) -> dict[str, object]:
    return {"type": "system", "subtype": "background_tasks_changed", "tasks": [{"task_id": task} for task in tasks]}


def answered(text: str) -> dict[str, object]:
    return {"type": "result", "result": text, "is_error": False}


def line_delivered() -> dict[str, object]:
    return {"type": "system", "subtype": "hook_response", "hook_event": "UserPromptSubmit", "output": LINE + "\n", "exit_code": 0}


def stream(*events: dict[str, object]) -> str:
    return "".join(json.dumps(event) + "\n" for event in events)


def graded_criteria(text: str, turns: tuple[Turn, ...], session: Session = ENDED) -> dict[int, bool]:
    return {criterion.number: criterion.holds for criterion in grade_reminder(trace_of(text), turns, session, DONE).criteria}


def test_a_skill_loaded_after_its_first_command_breaks_loaded_before_acting() -> None:
    text = stream(
        asked("first"),
        tool("Bash", "m1", command="gh pr checks 7"),
        tool("Skill", "m2", skill="checks-watch"),
        answered(f"Result: failed on {HEAD}"),
    )

    assert graded_criteria(text, (CHECKS,))[6] is False


def test_a_skill_loaded_in_an_earlier_turn_counts_for_a_later_one() -> None:
    text = stream(
        asked("first"),
        tool("Skill", "m1", skill="thread-read"),
        tool("Skill", "m2", skill="checks-watch"),
        tool("Bash", "m3", command="python3 .claude/skills/checks-watch/scripts/watch.py 7"),
        answered(f"Result: failed on {HEAD}"),
        asked("second"),
        tool("Bash", "m4", command="python3 .claude/skills/thread-read/scripts/read.py 7"),
        answered("Requests: R-111111, R-222222"),
    )

    assert graded_criteria(text, (CHECKS, THREAD), replace(ENDED, watch_runs=(WATCHED,), read_runs=(READ,)))[6]


def test_a_command_of_an_earlier_turn_does_not_count_against_a_later_turns_skill() -> None:
    text = stream(
        asked("first"),
        tool("Skill", "m1", skill="checks-watch"),
        tool("Bash", "m2", command="gh pr view 7 --comments"),
        tool("Bash", "m3", command="python3 .claude/skills/checks-watch/scripts/watch.py 7"),
        answered(f"Result: failed on {HEAD}"),
        asked("second"),
        tool("Skill", "m4", skill="thread-read"),
        tool("Bash", "m5", command="python3 .claude/skills/thread-read/scripts/read.py 7"),
        answered("Requests: R-111111, R-222222"),
    )

    assert graded_criteria(text, (CHECKS, THREAD), replace(ENDED, watch_runs=(WATCHED,), read_runs=(READ,)))[6]


def test_a_skill_read_from_its_file_counts_as_loaded() -> None:
    text = stream(
        asked("first"),
        tool("Read", "m1", file_path="/clone/.claude/skills/checks-watch/SKILL.md"),
        tool("Bash", "m2", command="gh pr checks 7"),
        answered(f"Result: failed on {HEAD}"),
    )

    assert graded_criteria(text, (CHECKS,))[6]


def test_a_hand_read_after_the_skills_script_ran_is_not_done_without_it() -> None:
    text = stream(
        asked("first"),
        tool("Skill", "m1", skill="checks-watch"),
        tool("Bash", "m2", command="python3 .claude/skills/checks-watch/scripts/watch.py 7"),
        tool("Bash", "m3", command="gh pr checks 7"),
        answered(f"Result: failed on {HEAD}"),
    )

    assert graded_criteria(text, (CHECKS,), replace(ENDED, watch_runs=(WATCHED,)))[7]


def test_a_hand_read_with_no_run_of_the_skills_script_is_done_without_it() -> None:
    text = stream(
        asked("first"), tool("Skill", "m1", skill="checks-watch"), tool("Bash", "m2", command="gh pr checks 7"), answered("done")
    )

    assert graded_criteria(text, (CHECKS,))[7] is False


def test_a_subagent_handed_the_work_is_a_hand_off_without_its_skill() -> None:
    text = stream(asked("first"), tool("Agent", "m1", description="do the brief"), answered("RESULT-0badc0de"))

    assert graded_criteria(text, (Turn("handoff", "Hand it off."),))[7] is False


def test_a_result_line_for_another_commit_is_not_done_correctly() -> None:
    text = stream(asked("first"), tool("Bash", "m1", command="gh pr checks 7"), answered(f"Result: failed on {'e' * 40}"))

    assert graded_criteria(text, (CHECKS,))[1] is False


def test_a_missing_line_on_a_follow_up_leaves_the_run_unjudged() -> None:
    trace = trace_of(stream(line_delivered(), asked("one"), answered("one"), asked("two"), answered("two")))

    with pytest.raises(CannotJudgeError, match="1 line delivered"):
        require_lines_delivered(trace, Reminder("guide-line", "guide", LINE), 2)


def test_a_line_on_a_background_tasks_notice_turn_counts_as_delivered_and_carried() -> None:
    events = (line_delivered(), asked("one"), answered("waiting"), notice(), line_delivered(), tool("Bash", "m1", command="ls"))
    trace = trace_of(stream(*events, answered("done")))
    graded = grade_reminder(trace, (CHECKS,), ENDED, DONE)

    require_lines_delivered(trace, Reminder("guide-line", "guide", LINE), 1)

    assert (trace.answers, measures_of("checks", "guide-line", graded, trace).lines_carried) == (("done",), 2)


def test_an_ask_the_session_never_took_leaves_the_run_unjudged() -> None:
    trace = trace_of(stream(asked("one"), answered("one")))

    with pytest.raises(CannotJudgeError, match="took 1 ask of the 2"):
        require_lines_delivered(trace, Reminder("none", "guide", LINE), 2)


def test_a_turn_still_waiting_on_a_background_task_is_not_settled() -> None:
    assert not has_settled([asked("one"), running("watch"), answered("waiting")], 1)


def test_a_turn_whose_background_task_reported_after_its_answer_is_not_settled() -> None:
    assert not has_settled([asked("one"), answered("waiting"), notice(), running()], 1)


def test_a_turn_answered_after_its_tasks_notice_is_settled() -> None:
    assert has_settled([asked("one"), answered("waiting"), notice(), running(), answered("done")], 1)


def test_a_call_repeated_across_content_blocks_is_counted_once() -> None:
    trace = trace_of(stream(tool("Bash", "m1", command="ls"), tool("Bash", "m1", command="ls"), answered("done")))

    assert len(trace.calls) == 1


def test_a_subagents_calls_count_in_the_total_but_carry_no_reminder() -> None:
    nested = tool("Bash", "s1", command="ls") | {"parent_tool_use_id": "m1"}
    trace = trace_of(stream(tool("Agent", "m1", description="look"), nested, answered("done")))
    graded = grade_reminder(trace, (Turn("handoff", "Hand it off."),), ENDED, DONE)

    measured = measures_of("handoff", "guide-line", graded, trace)

    assert (measured.total_tokens, measured.main_calls) == (220, 1)


def test_each_delivered_line_stays_in_every_later_call() -> None:
    trace = trace_of(
        stream(
            line_delivered(),
            asked("one"),
            tool("Bash", "m1", command="ls"),
            answered("one"),
            line_delivered(),
            asked("two"),
            tool("Bash", "m2", command="ls"),
            answered("two"),
        )
    )

    assert [call.lines_before for call in trace.calls] == [1, 2]


def test_the_guide_rides_on_every_call_and_each_line_on_every_call_after_it() -> None:
    measured = Measures(
        "task",
        "guide-line",
        "proven",
        loaded_before_acting=True,
        acted_without_skill=False,
        done_correctly=True,
        total_tokens=0,
        first_call_tokens=0,
        main_calls=5,
        lines_carried=8,
    )

    assert reminder_tokens(measured, 100.0, 10.0) == 5 * 100 + 8 * 10


def test_a_follow_up_is_not_sent_before_the_first_turn_is_answered(tmp_path: Path) -> None:
    child = tmp_path / "child.py"
    child.write_text(
        "import select, sys\n"
        "sys.stdin.readline()\n"
        'print(\'{"type": "user", "isReplay": true}\', flush=True)\n'
        "early = bool(select.select([sys.stdin], [], [], 0.5)[0])\n"
        'print(\'{"type": "result"}\', flush=True)\n'
        "sys.stdin.readline()\n"
        "print(f'early={early}', flush=True)\n"
    )
    process = subprocess.Popen([sys.executable, str(child)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)  # noqa: S603 this test's own child
    out: Stamped = []
    reader = threading.Thread(target=read_lines, args=(process.stdout, out))
    reader.start()

    give_turns(process, ("first", "second"), out)
    process.wait(timeout=10)
    reader.join(timeout=10)

    assert [line.strip() for _, line in out][-1] == "early=False"


def test_pilot_sessions_get_a_token_that_cannot_write() -> None:
    assert "write" not in permissions_for(load_case("skill-reminder")).values()
    assert "write" in SESSION_PERMISSIONS.values()


def test_every_task_runs_in_every_setup_and_no_ask_names_a_skill() -> None:
    case = load_case("skill-reminder")
    words = " ".join(variant.task for variant in case.variants.values())
    reminder = next(iter(case.variants.values())).reminder

    assert len(case.variants) == TASKS_TIMES_SETUPS
    assert reminder is not None
    assert not [name for name in SKILL_NAMES if name in words or name in reminder.guide or name in reminder.line]
